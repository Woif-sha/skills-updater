import hashlib
from dataclasses import replace
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import zipfile

from scripts import mcp_transfer as transfer


class TransferTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.events = []
        lookup = mock.patch.object(transfer.shutil, "which", return_value="curl")
        lookup.start()
        self.addCleanup(lookup.stop)

    def event(self, phase, **fields):
        self.events.append((phase, fields))

    def asset(self, name, data):
        return transfer.Asset(
            name, f"https://example.test/{name}.zip", f"{name}.zip",
            "sha256", hashlib.sha256(data).hexdigest(), len(data),
        )

    def download_one_at_a_time(self, assets, directory, connections):
        with transfer.stream_assets(assets, directory, connections, 1, self.event) as jobs:
            return {name: task.result() for task, name in jobs.items()}

    def test_large_packages_use_32_or_64_ranges_one_package_at_a_time(self):
        for concurrency in (32, 64):
            with self.subTest(concurrency=concurrency):
                directory = self.root / str(concurrency)
                assets = [self.asset("ghidra", bytes(range(64))),
                          replace(self.asset("jdk", bytes(range(64))), size=None)]
                ready = threading.Barrier(concurrency, timeout=5)
                completed = {asset.name: [] for asset in assets}

                def fetch(curl, asset, partial, event, stop, *, byte_range):
                    start, end = byte_range
                    if partial.name == "probe" and asset.name == "jdk":
                        self.assertEqual(len(completed["ghidra"]), concurrency)
                    if partial.name != "probe":
                        ready.wait()
                        completed[asset.name].append(byte_range)
                    partial.write_bytes(bytes(range(start, end + 1)))
                    return 0, 206, f"bytes {start}-{end}/64", ""

                with mock.patch.object(transfer, "_transfer_attempt", side_effect=fetch), mock.patch.multiple(
                    transfer, _MIN_RANGE_SIZE=1, _MIN_PARALLEL_SIZE=8,
                ):
                    files = self.download_one_at_a_time(assets, directory, concurrency)

                self.assertEqual(set(files), {"ghidra", "jdk"})
                for name, path in files.items():
                    self.assertEqual(len(completed[name]), concurrency)
                    self.assertEqual(path.read_bytes(), bytes(range(64)))

    def test_windows_curl_writeout_preserves_http_status_and_range(self):
        asset = self.asset("jdk", b"data")
        partial = self.root / "part"
        partial.touch()
        process = mock.MagicMock()
        process.__enter__.return_value = process
        process.wait.return_value = 0
        process.poll.return_value = 0
        process.stdout.read.return_value = b"206\r\nbytes 0-0/4"
        with mock.patch.object(transfer.subprocess, "Popen", return_value=process):
            result = transfer._transfer_attempt(
                "curl", asset, partial, self.event, threading.Event(), byte_range=(0, 0),
            )
        self.assertEqual(result, (0, 206, "bytes 0-0/4", ""))

    def test_range_ignored_uses_one_stream_from_same_url(self):
        asset = self.asset("jdk", b"data")
        requests = []

        def fetch(curl, item, partial, event, stop, *, byte_range=None):
            requests.append((item.url, byte_range))
            if byte_range:
                return 63, 200, "", "maximum filesize exceeded"
            partial.write_bytes(b"data")
            return 0, 200, "", ""

        with mock.patch.object(transfer, "_transfer_attempt", side_effect=fetch), mock.patch.object(
            transfer, "_MIN_PARALLEL_SIZE", 1,
        ):
            files = self.download_one_at_a_time([asset], self.root, 64)

        self.assertEqual(requests, [(asset.url, (0, 0)), (asset.url, None)])
        self.assertEqual(files["jdk"].read_bytes(), b"data")
        self.assertIn("download_range_unavailable", [phase for phase, _ in self.events])

    def test_wrong_content_range_stops_before_publishing(self):
        asset = self.asset("jdk", b"abcdefgh")

        def fetch(curl, item, partial, event, stop, *, byte_range):
            start, end = byte_range
            partial.write_bytes(b"a" * (end - start + 1))
            header = "bytes 0-0/8" if partial.name == "probe" else f"bytes {start}-{end}/9"
            return 0, 206, header, ""

        with mock.patch.object(transfer, "_transfer_attempt", side_effect=fetch), mock.patch.multiple(
            transfer, _MIN_RANGE_SIZE=1, _MIN_PARALLEL_SIZE=1,
        ), self.assertRaisesRegex(transfer.TransferError, "Invalid HTTP range"):
            self.download_one_at_a_time([asset], self.root, 4)

        self.assertFalse((self.root / asset.filename).exists())

    def test_transient_failure_keeps_partial_for_retry_of_same_asset(self):
        asset = self.asset("jdk", b"headtail")
        calls = []

        def fetch(curl, item, partial, event, stop):
            calls.append(item)
            if len(calls) == 1:
                partial.write_bytes(b"head")
                return 18, 200, "", "partial transfer"
            self.assertEqual(partial.read_bytes(), b"head")
            with partial.open("ab") as payload:
                payload.write(b"tail")
            return 0, 206, "", ""

        with mock.patch.object(transfer, "_transfer_attempt", side_effect=fetch):
            files = self.download_one_at_a_time([asset], self.root, 1)

        self.assertEqual(calls, [asset, asset])
        self.assertEqual(files["jdk"].read_bytes(), b"headtail")
        self.assertIn("download_retry", [phase for phase, _ in self.events])

    def test_digest_mismatch_fails_without_publishing_asset(self):
        asset = self.asset("jdk", b"trusted")

        def fetch(curl, item, partial, event, stop):
            partial.write_bytes(b"corrupt")
            return 0, 200, "", ""

        with mock.patch.object(transfer, "_transfer_attempt", side_effect=fetch) as process:
            with self.assertRaisesRegex(transfer.TransferError, "SHA256 mismatch"):
                self.download_one_at_a_time([asset], self.root, 1)

        process.assert_called_once()
        self.assertFalse((self.root / asset.filename).exists())
        self.assertEqual(self.events[-1][0], "download_failed")

    def test_definitive_http_failure_does_not_retry(self):
        asset = self.asset("jdk", b"data")
        with mock.patch.object(transfer, "_transfer_attempt", return_value=(22, 403, "", "")) as attempt:
            with self.assertRaisesRegex(transfer.TransferError, "HTTP 403"):
                self.download_one_at_a_time([asset], self.root, 1)
        attempt.assert_called_once()

    @unittest.skipUnless(sys.platform == "win32", "IDM is a Windows downloader")
    def test_idm_cache_accepts_short_paths_and_rejects_junctions(self):
        import ctypes
        from ctypes import wintypes

        cache = self.root / "IDM cache with a long name"
        (cache / "nested").mkdir(parents=True)
        link = self.root / "linked-cache"
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(cache)],
                       check=True, capture_output=True, timeout=10)
        executable = self.root / "IDMan.exe"
        for path in (link, link / "nested"):
            with self.subTest(cache=path), self.assertRaisesRegex(transfer.TransferError, "without links"):
                transfer.IdmDownload(executable, path).new_directory()

        with self.subTest(cache="short path"):
            short_name = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
            short_name.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
            short_name.restype = wintypes.DWORD
            buffer = ctypes.create_unicode_buffer(2048)
            length = short_name(str(cache), buffer, len(buffer))
            if not 0 < length < len(buffer) or Path(buffer.value) == cache:
                self.skipTest("Windows did not generate an 8.3 alias for the test cache")
            directory = transfer.IdmDownload(executable, Path(buffer.value)).new_directory()
            self.assertTrue(directory.parent.samefile(cache))

    @unittest.skipUnless(sys.platform == "win32", "IDM is a Windows downloader")
    def test_idm_waits_for_writer_and_checks_the_closed_archive(self):
        asset = self.asset("jdk", b"trusted")
        archive = self.root / asset.filename
        self.assertFalse(transfer._idm_output_ready(asset, archive))
        with archive.open("wb") as output:
            output.write(b"corrupt")
            output.flush()
            self.assertFalse(transfer._idm_output_ready(asset, archive))
        with self.assertRaisesRegex(transfer.TransferError, "SHA256 mismatch"):
            transfer._idm_output_ready(asset, archive)

    @unittest.skipUnless(sys.platform == "win32", "IDM is a Windows downloader")
    def test_idm_submission_is_not_reported_as_completed_download(self):
        process = mock.Mock()
        process.poll.return_value = 0
        asset = self.asset("jdk", b"trusted")
        with mock.patch.object(transfer.subprocess, "Popen", return_value=process), mock.patch.object(
            transfer, "_IDM_DOWNLOAD_TIMEOUT", 0,
        ), self.assertRaisesRegex(transfer.TransferError, "IDM did not publish"):
            transfer._download_with_idm("IDMan.exe", asset, self.root, self.event, threading.Event())
        self.assertEqual([phase for phase, _ in self.events], ["download_started"])

    def test_zip_rejects_unsafe_members_before_creating_destination(self):
        symlink = zipfile.ZipInfo("jdk/bin/java.exe")
        symlink.create_system = 3
        symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
        reparse = zipfile.ZipInfo("jdk/bin/alias")
        reparse.create_system = 0
        reparse.external_attr = stat.FILE_ATTRIBUTE_REPARSE_POINT
        cases = [
            ("traversal", ["../outside"]),
            ("absolute", ["/outside"]),
            ("windows_drive", ["C:/outside"]),
            ("windows_alternate_stream", ["jdk/bin/java.exe:stream"]),
            ("windows_reserved", ["jdk/AUX.dll"]),
            ("ancestor_case_collision", ["JDK/lib/a.jar", "jdk/lib/b.jar"]),
            ("file_is_parent", ["jdk/bin", "jdk/bin/java.exe"]),
            ("links", [symlink]),
            ("reparse", [reparse]),
        ]
        for name, members in cases:
            with self.subTest(name=name):
                archive_path = self.root / f"{name}.zip"
                with zipfile.ZipFile(archive_path, mode="w") as archive:
                    for member in members:
                        archive.writestr(member, b"entry")
                destination = self.root / name
                with self.assertRaises(transfer.TransferError):
                    transfer.extract_zip(archive_path, destination)
                self.assertFalse(destination.exists())

    def test_valid_zip_extracts_explicit_and_implicit_directories(self):
        archive_path = self.root / "jdk.zip"
        with zipfile.ZipFile(archive_path, mode="w") as archive:
            archive.writestr("jdk/", b"")
            archive.writestr("jdk/bin/java.exe", b"java")
            archive.writestr("jdk/lib/modules", b"modules")
        destination = self.root / "stage"

        transfer.extract_zip(archive_path, destination)

        self.assertEqual((destination / "jdk/bin/java.exe").read_bytes(), b"java")
        self.assertEqual((destination / "jdk/lib/modules").read_bytes(), b"modules")


if __name__ == "__main__":
    unittest.main()
