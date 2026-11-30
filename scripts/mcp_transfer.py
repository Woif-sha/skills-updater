"""Fetch verified software assets and extract ZIPs into private staging directories."""

from __future__ import annotations

import concurrent.futures
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlsplit
import zipfile


class TransferError(RuntimeError):
    """An asset could not be fetched, verified, or staged."""


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    filename: str
    algorithm: str
    digest: str
    size: int | None = None


_RETRYABLE_CURL_CODES = {5, 6, 7, 18, 28, 35, 52, 55, 56}
_RETRYABLE_HTTP_CODES = {408, 429, 500, 502, 503, 504}
_ATTEMPTS = 4
_PROGRESS_INTERVAL = 15
_MIN_RANGE_SIZE = 1024 * 1024
_MIN_PARALLEL_SIZE = 8 * _MIN_RANGE_SIZE
_MAX_DOWNLOAD_CONNECTIONS = 64
_IDM_DOWNLOAD_TIMEOUT = 3600


@dataclass(frozen=True)
class IdmDownload:
    executable: Path
    cache: Path

    def new_directory(self) -> Path:
        # Windows short names can differ from their resolved spelling without any reparse point.
        if (not self.cache.is_dir() or ".." in self.cache.parts
                or any(_is_link(path) for path in (self.cache, *self.cache.parents))):
            raise TransferError(f"IDM cache must be an existing directory without links: {self.cache}")
        return Path(tempfile.mkdtemp(prefix="skills-updater-idm-", dir=self.cache))


@contextmanager
def stream_assets(assets, directory, concurrency, concurrent_assets, event, *, idm=None):
    """Start rolling downloads and expose each future with its asset name."""
    if type(concurrency) is not int or not 1 <= concurrency <= _MAX_DOWNLOAD_CONNECTIONS:
        raise TransferError(f"Download concurrency must be between 1 and {_MAX_DOWNLOAD_CONNECTIONS}.")
    if type(concurrent_assets) is not int or not 1 <= concurrent_assets <= 4:
        raise TransferError("Concurrent downloads must be between 1 and 4.")
    _validate_assets(assets)
    curl = None
    if idm is None:
        curl = shutil.which("curl.exe" if os.name == "nt" else "curl")
        if not curl:
            raise TransferError("curl is required to download software assets.")
    elif not idm.executable.is_file():
        raise TransferError(f"IDM executable is missing: {idm.executable}")
    directory.mkdir(parents=True, exist_ok=True)
    if _is_link(directory):
        raise TransferError(f"Download directory is a link: {directory}")

    event_lock = threading.Lock()
    stops = {asset.name: threading.Event() for asset in assets}

    def publish(phase, **fields):
        with event_lock:
            event(phase, **fields)

    def download(asset):
        try:
            if idm is not None:
                return _download_with_idm(idm.executable, asset, directory, publish, stops[asset.name])
            path = _download(curl, asset, directory, concurrency, publish, stops[asset.name])
        except (OSError, TransferError) as exc:
            publish("download_failed", name=asset.name, error_message=str(exc))
            raise TransferError(f"{asset.name}: {exc}") from exc
        return path

    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrent_assets) as workers:
        jobs = {workers.submit(download, asset): asset.name for asset in assets}
        try:
            yield jobs
        finally:
            for stop in stops.values():
                stop.set()
            for task in jobs:
                task.cancel()


def _download_with_idm(executable, asset, directory, event, stop):
    archive = directory / asset.filename
    if os.path.lexists(archive):
        raise TransferError(f"IDM output already exists: {archive}")
    if stop.is_set():
        raise TransferError("Download cancelled.")
    process = subprocess.Popen(
        [str(executable), "/n", "/d", asset.url, "/p", str(directory), "/f", asset.filename],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    fields = {"name": asset.name, "path": str(archive)}
    event("download_started", **fields, bytes_total=asset.size, backend="idm")
    deadline = time.monotonic() + _IDM_DOWNLOAD_TIMEOUT
    while not stop.is_set():
        code = process.poll()
        if code not in (None, 0):
            raise TransferError(f"IDM rejected the download with exit code {code}: {archive}")
        if _idm_output_ready(asset, archive):
            event("download_verified", **fields, reused=False)
            return archive
        if time.monotonic() >= deadline:
            break
        stop.wait(1)
    if stop.is_set():
        raise TransferError(f"Stopped waiting for IDM: {archive}")
    raise TransferError(f"IDM did not publish the download in {_IDM_DOWNLOAD_TIMEOUT} seconds: {archive}")


def _idm_output_ready(asset, archive):
    """Verify the output only after IDM closes its write handle."""
    if not os.path.lexists(archive):
        return False
    import ctypes
    from ctypes import wintypes

    if _is_link(archive):
        raise TransferError(f"IDM output is a link: {archive}")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    open_file.restype = wintypes.HANDLE
    # GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL
    handle = open_file(str(archive), 0x80000000, 1, None, 3, 0x80, None)
    if handle == wintypes.HANDLE(-1).value:
        error = ctypes.get_last_error()
        if error in (2, 32, 33):  # file not found or still in use by the writer
            return False
        raise ctypes.WinError(error)
    try:
        _verify_asset(asset, archive)
    finally:
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle(handle)
    return True


def _validate_assets(assets: Sequence[Asset]) -> None:
    names: set[str] = set()
    filenames: set[str] = set()
    for asset in assets:
        _validate_path_part(asset.filename)
        filename = asset.filename.casefold()
        if (
            not asset.name
            or asset.name in names
            or filename in filenames
            or filename.endswith(".part")
        ):
            raise TransferError(f"Invalid or duplicate asset: {asset.name!r}, {asset.filename!r}")
        names.add(asset.name)
        filenames.add(filename)
        url = urlsplit(asset.url)
        if url.scheme != "https" or not url.hostname or url.username is not None or url.fragment:
            raise TransferError(f"{asset.name}: asset source must be an HTTPS URL without credentials.")
        lengths = {"sha1": 40, "sha256": 64}
        if asset.algorithm not in lengths or not re.fullmatch(
            r"[0-9a-fA-F]+", asset.digest
        ) or len(asset.digest) != lengths[asset.algorithm]:
            raise TransferError(f"{asset.name}: invalid official download digest.")
        if asset.size is not None and (type(asset.size) is not int or asset.size < 1):
            raise TransferError(f"{asset.name}: invalid official download size.")


def _download(
    curl: str,
    asset: Asset,
    directory: Path,
    concurrency: int,
    event: Callable[..., None],
    stop: threading.Event,
) -> Path:
    archive = directory / asset.filename
    partial = archive.with_name(archive.name + ".part")
    fields = {"name": asset.name, "path": str(archive)}
    if _is_link(archive):
        raise TransferError(f"Staged asset is a link: {archive}")
    if archive.exists():
        _verify_asset(asset, archive)
        event("download_verified", **fields, reused=True)
        return archive

    with partial.open("xb"):
        pass
    size = None
    if concurrency > 1 and (asset.size is None or asset.size >= _MIN_PARALLEL_SIZE):
        size = _probe_ranges(curl, asset, directory, event, stop)
    if size is not None and size >= _MIN_PARALLEL_SIZE:
        segments = min(concurrency, size // _MIN_RANGE_SIZE)
        event("download_started", **fields, bytes_total=size, connections=segments)
        _download_ranges(curl, asset, partial, size, segments, event, stop)
    else:
        event("download_started", **fields, bytes_total=asset.size or size, connections=1)
        _retry_transfer(asset, partial, event, stop, lambda: _transfer_attempt(
            curl, asset, partial, event, stop
        ))
    _verify_asset(asset, partial)
    partial.rename(archive)
    event("download_verified", **fields, reused=False)
    return archive


def _retry_transfer(asset, partial, event, stop, transfer, *, range_probe=False):
    for attempt in range(1, _ATTEMPTS + 1):
        code, http_code, content_range, output = transfer()
        if code == 0 or (range_probe and code == 63 and http_code == 200):
            return http_code, content_range
        retryable = code in _RETRYABLE_CURL_CODES or (
            code == 22 and http_code in _RETRYABLE_HTTP_CODES
        )
        diagnostic = f"curl exit {code}, HTTP {http_code:03d}: {output or 'no diagnostic'}"
        if not retryable or attempt == _ATTEMPTS:
            raise TransferError(f"Download failed after {attempt} attempt(s). {diagnostic}")
        event("download_retry", name=asset.name, path=str(partial),
              attempt=attempt + 1, error_message=diagnostic)
        if stop.wait(2 ** (attempt - 1)):
            raise TransferError("Download cancelled.")


def _probe_ranges(curl, asset, directory, event, stop):
    with tempfile.TemporaryDirectory(dir=directory, prefix=".mcp-range-probe-") as workspace:
        probe = Path(workspace) / "probe"
        probe.touch()
        status, header = _retry_transfer(
            asset, probe, event, stop, lambda: _transfer_attempt(
                curl, asset, probe, event, stop, byte_range=(0, 0)
            ), range_probe=True,
        )
        if status == 200:
            event("download_range_unavailable", name=asset.name, path=str(directory / asset.filename))
            return None
        match = re.fullmatch(r"bytes 0-0/([1-9][0-9]*)", header)
        if status != 206 or not match or probe.stat().st_size != 1:
            raise TransferError(f"Invalid HTTP range probe: HTTP {status}, Content-Range {header!r}")
        size = int(match[1])
        if asset.size is not None and asset.size != size:
            raise TransferError(f"Range size does not match the published size of {asset.filename}.")
        return size


def _download_ranges(curl, asset, partial, size, segments, event, stop):
    with tempfile.TemporaryDirectory(dir=partial.parent, prefix=".mcp-ranges-") as workspace:
        parts = [Path(workspace) / f"{index:02d}.part" for index in range(segments)]
        for part in parts:
            part.touch()

        def pull(index):
            start = index * size // segments
            end = (index + 1) * size // segments - 1
            part = parts[index]
            status, header = _retry_transfer(
                asset, part, publish, stop, lambda: _transfer_attempt(
                    curl, asset, part, publish, stop, byte_range=(start, end)
                ),
            )
            if (status != 206 or header != f"bytes {start}-{end}/{size}"
                    or part.stat().st_size != end - start + 1):
                raise TransferError(f"Invalid HTTP range {start}-{end}: HTTP {status}, Content-Range {header!r}")

        event_lock = threading.Lock()

        def publish(phase, **fields):
            with event_lock:
                event(phase, **fields)

        with concurrent.futures.ThreadPoolExecutor(max_workers=segments) as workers:
            pending = {workers.submit(pull, index) for index in range(segments)}
            previous_time, previous_size = time.monotonic(), 0
            try:
                while pending:
                    completed, pending = concurrent.futures.wait(
                        pending, timeout=_PROGRESS_INTERVAL,
                        return_when=concurrent.futures.FIRST_COMPLETED,
                    )
                    for task in completed:
                        task.result()
                    now = time.monotonic()
                    if not pending or now - previous_time >= _PROGRESS_INTERVAL:
                        downloaded = sum(part.stat().st_size for part in parts)
                        elapsed = now - previous_time
                        speed = round(max(0, downloaded - previous_size) / elapsed) if elapsed > 0 else 0
                        publish("download_progress", name=asset.name, path=str(partial),
                                bytes_downloaded=downloaded, bytes_total=size, bytes_per_second=speed)
                        previous_size, previous_time = downloaded, now
            except BaseException:
                stop.set()
                for task in pending:
                    task.cancel()
                raise

        with partial.open("wb") as output:
            for part in parts:
                with part.open("rb") as source:
                    shutil.copyfileobj(source, output, length=_MIN_RANGE_SIZE)


def _transfer_attempt(
    curl: str,
    asset: Asset,
    partial: Path,
    event: Callable[..., None],
    stop: threading.Event,
    *,
    byte_range: tuple[int, int] | None = None,
) -> tuple[int, int, str, str]:
    if stop.is_set():
        raise TransferError("Download cancelled.")
    args = [
        curl, "--disable", "--silent", "--show-error", "--fail", "--location",
        "--max-redirs", "5", "--proto", "=https", "--proto-redir", "=https",
        "--connect-timeout", "15", "--speed-limit", "1024", "--speed-time", "60",
        "--write-out", "%{response_code}\\n%header{content-range}", "--output", str(partial),
    ]
    previous_size = partial.stat().st_size
    if byte_range:
        start, end = byte_range
        args.extend(["--range", f"{start}-{end}", "--max-filesize", str(end - start + 1)])
    elif previous_size:
        args.extend(["--continue-at", str(previous_size)])
    args.extend(["--", asset.url])
    with tempfile.TemporaryFile() as diagnostics:
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=diagnostics) as process:
            previous_time = time.monotonic()
            try:
                while True:
                    try:
                        code = process.wait(timeout=1)
                        break
                    except subprocess.TimeoutExpired:
                        if stop.is_set():
                            raise TransferError("Download cancelled.")
                        if byte_range or time.monotonic() - previous_time < _PROGRESS_INTERVAL:
                            continue
                        size = partial.stat().st_size
                        now = time.monotonic()
                        event(
                            "download_progress",
                            name=asset.name,
                            path=str(partial),
                            bytes_downloaded=size,
                            bytes_total=asset.size,
                            bytes_per_second=round((size - previous_size) / (now - previous_time)),
                        )
                        previous_size, previous_time = size, now
                assert process.stdout is not None
                status, _, content_range = process.stdout.read().decode("ascii", errors="replace").partition("\n")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        diagnostics.seek(0)
        detail = diagnostics.read(4096).decode("utf-8", errors="replace").strip()
    status = status.strip()
    return code, int(status) if status.isdigit() else 0, content_range.strip(), detail


def _verify_asset(asset: Asset, path: Path) -> None:
    if asset.size is not None and path.stat().st_size != asset.size:
        raise TransferError(f"Size mismatch for {asset.filename}. Expected {asset.size} bytes.")
    digest = hashlib.new(asset.algorithm)
    with path.open("rb") as payload:
        for block in iter(lambda: payload.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != asset.digest.lower():
        raise TransferError(f"{asset.algorithm.upper()} mismatch for {asset.filename}.")


def extract_zip(path: Path, destination: Path) -> None:
    """Reject unsafe Windows ZIP entries before writing anything to destination."""
    try:
        with zipfile.ZipFile(path) as archive:
            _validate_zip(archive)
            destination.mkdir()
            archive.extractall(destination)
    except (OSError, RuntimeError, zipfile.BadZipFile, NotImplementedError) as exc:
        raise TransferError(f"Cannot extract {path.name}: {exc}") from exc


def _validate_zip(archive: zipfile.ZipFile) -> None:
    seen_paths: set[str] = set()
    nodes: dict[str, tuple[str, bool]] = {}
    for member in archive.infolist():
        raw_name = member.orig_filename
        parts = raw_name.removesuffix("/").split("/")
        member_is_directory = member.is_dir()
        mode_type = stat.S_IFMT(member.external_attr >> 16)
        expected_type = stat.S_IFDIR if member_is_directory else stat.S_IFREG
        is_reparse = member.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT
        if mode_type not in (0, expected_type) or is_reparse:
            raise TransferError(f"ZIP contains a link or unsupported member: {raw_name!r}")

        for index, part in enumerate(parts):
            _validate_path_part(part)
            path = "/".join(parts[: index + 1])
            key = path.casefold()
            is_directory = index < len(parts) - 1 or member_is_directory
            if nodes.setdefault(key, (path, is_directory)) != (path, is_directory):
                raise TransferError(f"ZIP contains an ambiguous Windows path: {raw_name!r}")
        if key in seen_paths:
            raise TransferError(f"ZIP contains a duplicate member: {raw_name!r}")
        seen_paths.add(key)


def _validate_path_part(part: str) -> None:
    if (
        not part
        or part in {".", ".."}
        or part.endswith((" ", "."))
        or any(char in '<>:"/\\|?*' or ord(char) < 32 for char in part)
        or PureWindowsPath(part).is_reserved()
    ):
        raise TransferError(f"Unsafe Windows path component: {part!r}")


def _is_link(path: Path) -> bool:
    try:
        attributes = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(attributes.st_mode) or bool(
        getattr(attributes, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )
