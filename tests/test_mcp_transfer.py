import hashlib
from pathlib import Path
import stat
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

    def test_downloads_run_concurrently_and_publish_verified_bytes(self):
        contents = {"jdk": b"jdk-data", "ghidra": b"ghidra-data"}
        ready = threading.Barrier(2, timeout=3)

        def fetch(curl, asset, partial, event, stop):
            ready.wait()
            partial.write_bytes(contents[asset.name])
            return 0, 200, ""

        with mock.patch.object(transfer, "_transfer_attempt", side_effect=fetch):
            files = transfer.download_assets(
                [self.asset(name, data) for name, data in contents.items()],
                self.root, 2, self.event,
            )

        self.assertEqual({name: path.read_bytes() for name, path in files.items()}, contents)
        self.assertEqual([path.name for path in sorted(self.root.iterdir())], ["ghidra.zip", "jdk.zip"])
        self.assertEqual(
            {fields["name"] for phase, fields in self.events if phase == "download_verified"},
            {"jdk", "ghidra"},
        )

    def test_transient_failure_keeps_partial_for_retry_of_same_asset(self):
        asset = self.asset("jdk", b"headtail")
        calls = []

        def fetch(curl, item, partial, event, stop):
            calls.append(item)
            if len(calls) == 1:
                partial.write_bytes(b"head")
                return 18, 200, "partial transfer"
            self.assertEqual(partial.read_bytes(), b"head")
            with partial.open("ab") as payload:
                payload.write(b"tail")
            return 0, 206, ""

        with mock.patch.object(transfer, "_transfer_attempt", side_effect=fetch):
            files = transfer.download_assets([asset], self.root, 1, self.event)

        self.assertEqual(calls, [asset, asset])
        self.assertEqual(files["jdk"].read_bytes(), b"headtail")
        self.assertIn("download_retry", [phase for phase, _ in self.events])

    def test_digest_mismatch_fails_without_publishing_asset(self):
        asset = self.asset("jdk", b"trusted")

        def fetch(curl, item, partial, event, stop):
            partial.write_bytes(b"corrupt")
            return 0, 200, ""

        with mock.patch.object(transfer, "_transfer_attempt", side_effect=fetch) as process:
            with self.assertRaisesRegex(transfer.TransferError, "SHA256 mismatch"):
                transfer.download_assets([asset], self.root, 1, self.event)

        process.assert_called_once()
        self.assertFalse((self.root / asset.filename).exists())
        self.assertEqual(self.events[-1][0], "download_failed")

    def test_definitive_http_failure_does_not_retry(self):
        asset = self.asset("jdk", b"data")
        with mock.patch.object(transfer, "_transfer_attempt", return_value=(22, 403, "")) as attempt:
            with self.assertRaisesRegex(transfer.TransferError, "HTTP 403"):
                transfer.download_assets([asset], self.root, 1, self.event)
        attempt.assert_called_once()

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
