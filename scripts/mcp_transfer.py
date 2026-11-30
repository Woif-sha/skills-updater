"""Fetch verified software assets and extract ZIPs into private staging directories."""

from __future__ import annotations

import concurrent.futures
from collections.abc import Callable, Sequence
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
_PROGRESS_INTERVAL = 5


def download_assets(
    assets: Sequence[Asset],
    directory: Path,
    concurrency: int,
    event: Callable[..., None],
) -> dict[str, Path]:
    """Download only the supplied assets, each from its single selected URL."""
    if not assets:
        return {}
    if type(concurrency) is not int or concurrency < 1:
        raise TransferError("Download concurrency must be a positive integer.")
    _validate_assets(assets)
    curl = shutil.which("curl.exe" if os.name == "nt" else "curl")
    if not curl:
        raise TransferError("curl is required to download software assets.")
    directory.mkdir(parents=True, exist_ok=True)
    if _is_link(directory):
        raise TransferError(f"Download directory is a link: {directory}")

    event_lock = threading.Lock()
    stop = threading.Event()

    def publish(phase: str, **fields: object) -> None:
        with event_lock:
            event(phase, **fields)

    def fetch(asset: Asset) -> Path:
        try:
            return _download(curl, asset, directory, publish, stop)
        except (OSError, TransferError) as exc:
            publish("download_failed", name=asset.name, error_message=str(exc))
            raise TransferError(f"{asset.name}: {exc}") from exc

    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as workers:
        tasks = {asset.name: workers.submit(fetch, asset) for asset in assets}
        try:
            result = {}
            errors = []
            for name, task in tasks.items():
                try:
                    result[name] = task.result()
                except TransferError as exc:
                    errors.append(str(exc))
            if errors:
                raise TransferError("\n".join(errors))
            return result
        except KeyboardInterrupt:
            stop.set()
            for task in tasks.values():
                task.cancel()
            raise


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

    # An interrupted transfer can only resume the partial created for this asset in this run.
    with partial.open("xb"):
        pass
    event("download_started", **fields, bytes_total=asset.size)
    for attempt in range(1, _ATTEMPTS + 1):
        code, http_code, output = _transfer_attempt(curl, asset, partial, event, stop)
        if code == 0:
            break
        retryable = code in _RETRYABLE_CURL_CODES or (
            code == 22 and http_code in _RETRYABLE_HTTP_CODES
        )
        diagnostic = f"curl exit {code}, HTTP {http_code:03d}: {output or 'no diagnostic'}"
        if not retryable or attempt == _ATTEMPTS:
            raise TransferError(f"Download failed after {attempt} attempt(s). {diagnostic}")
        event("download_retry", **fields, attempt=attempt + 1, error_message=diagnostic)
        if stop.wait(2 ** (attempt - 1)):
            raise TransferError("Download cancelled.")
    _verify_asset(asset, partial)
    partial.rename(archive)
    event("download_verified", **fields, reused=False)
    return archive


def _transfer_attempt(
    curl: str,
    asset: Asset,
    partial: Path,
    event: Callable[..., None],
    stop: threading.Event,
) -> tuple[int, int, str]:
    if stop.is_set():
        raise TransferError("Download cancelled.")
    args = [
        curl, "--disable", "--silent", "--show-error", "--fail", "--location",
        "--max-redirs", "5", "--proto", "=https", "--proto-redir", "=https",
        "--connect-timeout", "15", "--speed-limit", "1024", "--speed-time", "60",
        "--write-out", "%{response_code}", "--output", str(partial),
    ]
    previous_size = partial.stat().st_size
    if previous_size:
        args.extend(["--continue-at", str(previous_size)])
    args.extend(["--", asset.url])
    with tempfile.TemporaryFile() as diagnostics:
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=diagnostics) as process:
            previous_time = time.monotonic()
            try:
                while True:
                    try:
                        code = process.wait(timeout=_PROGRESS_INTERVAL)
                        break
                    except subprocess.TimeoutExpired:
                        if stop.is_set():
                            raise TransferError("Download cancelled.")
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
                status = process.stdout.read()
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        diagnostics.seek(0)
        detail = diagnostics.read(4096).decode("utf-8", errors="replace").strip()
    return code, int(status) if status.isdigit() else 0, detail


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
