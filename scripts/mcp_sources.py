"""Resolve releases for the installed MCP software inventory without downloading packages."""
from __future__ import annotations

import json
import math
import ssl
import time
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
from pathlib import Path
from typing import Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen


NPM_REGISTRY = "https://registry.npmmirror.com"
_METADATA_LIMIT = 8 * 1024 * 1024
_METADATA_ATTEMPTS = 4
_METADATA_RETRY_BUDGET = 300
_VERSION = re.compile(r"v?(\d+(?:\.\d+){0,3})(?:\+(\d+))?")


class SourceError(ValueError):
    """The selected source could not establish a release identity."""


@dataclass(frozen=True)
class Release:
    version: str
    url: str | None = None
    filename: str | None = None
    digest_algorithm: str | None = None
    digest: str | None = None
    size: int | None = None
    tag: str | None = None
    java_major: int | None = None
    java_maximum: int | None = None
    stable_source: str | None = None
    node_engine: str | None = None


def version_key(version: str) -> tuple[int, ...]:
    match = _VERSION.fullmatch(version.strip())
    if match is None:
        raise SourceError(f"Unsupported stable version: {version!r}")
    fields = tuple(map(int, match[1].split(".")))
    return fields + (0,) * (4 - len(fields)) + (int(match[2] or 0),)


def node_engine_accepts(version: str, constraint: str) -> bool:
    """Compare the npm range forms used by REA, failing on unknown syntax."""
    candidate = version_key(version)[:3]

    def accepts_term(term: str) -> bool:
        match = re.fullmatch(r"(\^|~|>=|<=|>|<|=)?v?(\d+(?:\.\d+){0,2})", term)
        if match is None:
            raise SourceError(f"Unsupported Node engine constraint: {constraint!r}")
        operator = match[1] or "="
        bound = version_key(match[2])[:3]
        major, minor, patch = bound
        if operator == "^":
            upper = (major + 1, 0, 0) if major else ((0, minor + 1, 0) if minor else (0, 0, patch + 1))
            return bound <= candidate < upper
        if operator == "~":
            upper = (major, minor + 1, 0) if "." in match[2] else (major + 1, 0, 0)
            return bound <= candidate < upper
        if operator == "=":
            width = match[2].count(".") + 1
            return candidate[:width] == bound[:width]
        return {
            ">=": candidate >= bound, "<=": candidate <= bound,
            ">": candidate > bound, "<": candidate < bound,
        }[operator]

    alternatives = [part.split() for part in constraint.split("||")]
    if not all(alternatives):
        raise SourceError(f"Empty Node engine constraint: {constraint!r}")
    # Validate every branch even when an earlier branch already matches.
    return any([all([accepts_term(term) for term in terms]) for terms in alternatives])


def resolve_release(
    name: str,
    entries: Mapping[str, dict],
    installed_version: str,
    *,
    rea_root: Path | None = None,
    ghidra_release: Release | None = None,
    ghidra_root: Path | None = None,
    on_retry=None,
) -> Release:
    """Resolve one configured release from its declared source."""
    try:
        entry = entries[name]
        source = entry["source"]
        expected = {
            "rea": ("npm", "latest-stable"),
            "codegraph": ("npm", "latest-stable"),
            "node": ("nodejs", "latest-compatible-on-installed-major"),
            "ghidra": ("github-releases", "latest-compatible-stable"),
            "jdk": ("adoptium", "latest-patch-on-required-major"),
            "jadx": ("rea-release-metadata", "pinned-by-rea"),
            "adb": ("android-sdk-repository", "latest-stable"),
            "apktool": ("github-releases", "latest-compatible-stable"),
        }[name]
        if (source["type"], entry["versionPolicy"]["mode"]) != expected:
            raise SourceError(f"Unsupported source or version policy for {name}")
        if name in {"rea", "codegraph"}:
            return _npm_release(source, on_retry)
        if name == "node":
            return _node_release(entry, installed_version, rea_root)
        if name == "ghidra":
            return _ghidra_release(entry, rea_root)
        if name == "jdk":
            return _jdk_release(entry, installed_version, ghidra_release, ghidra_root)
        if name == "jadx":
            return _jadx_release(source, rea_root)
        if name == "adb":
            return _adb_release(source)
        return _apktool_release(source)
    except SourceError:
        raise
    except (AttributeError, KeyError, OSError, TypeError, ValueError, ET.ParseError) as exc:
        raise SourceError(f"Cannot resolve {name} release: {exc}") from exc


def _https(url: str) -> str:
    address = urlsplit(url)
    if address.scheme != "https" or not address.hostname or address.username or address.password:
        raise SourceError("Expected an HTTPS release URL without embedded credentials")
    return url


def _retry_after(value: str | None) -> float:
    if not value:
        return 0
    if value.isdecimal():
        return float(value)
    try:
        date = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, date.replace(tzinfo=date.tzinfo or timezone.utc).timestamp() - time.time())


def _metadata_delay(error: Exception, url: str, attempt: int) -> float | None:
    delay = 2 ** (attempt - 1)
    if isinstance(error, HTTPError):
        headers = error.headers or {}
        retry_after = _retry_after(headers.get("Retry-After"))
        github = urlsplit(url).hostname == "api.github.com"
        if github and error.code in {403, 429}:
            remaining = headers.get("X-RateLimit-Remaining")
            reset = headers.get("X-RateLimit-Reset", "")
            if remaining == "0" and reset.isdecimal():
                return max(delay, retry_after, math.ceil(int(reset) - time.time()) + 1)
            if retry_after:
                return max(delay, retry_after)
            body = error.read(4096).lower()
            if error.code == 429 or remaining == "0" or b"rate limit" in body:
                return 60 * delay
        if error.code in {408, 429, 500, 502, 503, 504}:
            return max(delay, retry_after)
        return None
    if isinstance(error, URLError):
        error = error.reason
    if isinstance(error, OSError) and not isinstance(error, ssl.SSLCertVerificationError):
        return delay
    if isinstance(error, IncompleteRead):
        return delay
    return None


def _read_text(url: str, *, on_retry=None) -> str:
    request = Request(_https(url), headers={"User-Agent": "skills-updater", "Accept": "*/*"})
    waited = 0
    for attempt in range(1, _METADATA_ATTEMPTS + 1):
        try:
            with urlopen(request, timeout=20) as response:
                _https(response.geturl())
                data = response.read(_METADATA_LIMIT + 1)
        except (OSError, IncompleteRead) as error:
            try:
                delay = _metadata_delay(error, url, attempt)
            finally:
                if isinstance(error, HTTPError):
                    error.close()
            if delay is None or attempt == _METADATA_ATTEMPTS:
                raise SourceError(f"Metadata request failed after {attempt} attempt(s): {error}") from error
            if waited + delay > _METADATA_RETRY_BUDGET:
                raise SourceError(
                    f"Metadata request stopped after {attempt} attempt(s): "
                    f"server cooldown is {math.ceil(delay)} seconds, above the remaining retry budget. {error}"
                ) from error
            if on_retry is not None:
                on_retry(attempt=attempt + 1, retry_in_seconds=delay, error_message=str(error))
            time.sleep(delay)
            waited += delay
            continue
        if len(data) > _METADATA_LIMIT:
            raise SourceError(f"Release metadata exceeds {_METADATA_LIMIT} bytes: {url}")
        return data.decode("utf-8")


def _read_json(url: str, **options):
    return json.loads(_read_text(url, **options))


def _installed_file(root: Path | None, relative: str) -> Path:
    if root is None:
        raise SourceError(f"Cannot read {relative} without a verified installed path")
    root = root.resolve(strict=True)
    path = (root / relative).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise SourceError(f"Installed metadata is outside the owned directory: {relative}")
    return path


def _required_one(items: list, description: str):
    if len(items) != 1:
        raise SourceError(f"Expected one {description}, found {len(items)}")
    return items[0]


def _validated_asset(
    version: str,
    url: str,
    filename: str,
    algorithm: str,
    digest: str,
    size: int | None,
    **details,
) -> Release:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", filename) or filename.endswith("."):
        raise SourceError(f"Invalid release asset filename: {filename!r}")
    length = {"sha256": 64, "sha1": 40}.get(algorithm)
    if length is None or not re.fullmatch(rf"[a-fA-F0-9]{{{length}}}", digest):
        raise SourceError(f"Missing or invalid published checksum for {filename}")
    if size is not None and (type(size) is not int or size <= 0):
        raise SourceError(f"Invalid published asset size for {filename}")
    return Release(version, _https(url), filename, algorithm, digest.lower(), size, **details)


def _github_repository(repository: str) -> str:
    if (not re.fullmatch(r"[\w.-]+/[\w.-]+", repository, flags=re.ASCII)
            or any(part in {".", ".."} for part in repository.split("/"))):
        raise SourceError(f"Invalid GitHub repository identity: {repository!r}")
    return repository


def _npm_repository(value: str) -> str:
    url = urlsplit(_https(value.removeprefix("git+")))
    if url.netloc.lower() != "github.com" or url.query or url.fragment:
        raise SourceError(f"Expected a GitHub npm repository identity: {value!r}")
    return _github_repository(url.path.strip("/").removesuffix(".git")).lower()


def _npm_release(source: dict, on_retry=None) -> Release:
    package = source["package"]
    if not re.fullmatch(r"(?:@[\w.-]+/)?[\w.-]+", package, flags=re.ASCII):
        raise SourceError(f"Invalid npm package name: {package!r}")
    url = f"{NPM_REGISTRY}/{quote(package, safe='@')}/latest"
    data = _read_json(url, on_retry=on_retry)
    repository = data["repository"]
    repository = repository["url"] if isinstance(repository, dict) else repository
    if data["name"] != package or _npm_repository(repository) != _npm_repository(source["repository"]):
        raise SourceError(f"npm release identity differs from the configured source for {package}")
    version_key(data["version"])
    return Release(data["version"], stable_source=url, node_engine=data.get("engines", {}).get("node"))


def _node_release(entry: dict, installed: str, rea_root: Path | None) -> Release:
    source = entry["source"]
    constraint = entry["versionPolicy"]["constraint"]
    if constraint != {"entry": "rea", "metadata": "package.json", "field": "engines.node"}:
        raise SourceError("Node compatibility requires the installed REA package.json engines.node")
    metadata = json.loads(_installed_file(rea_root, "package.json").read_text(encoding="utf-8"))
    engine = metadata["engines"]["node"]
    major = version_key(installed)[0]
    arch = entry["installation"]["architecture"]
    versions = _read_json(source["index"])
    candidates = [
        row["version"] for row in versions
        if re.fullmatch(rf"v{major}\.\d+\.\d+", row["version"])
        and f"win-{arch}-zip" in row["files"]
        and node_engine_accepts(row["version"], engine)
    ]
    if not candidates:
        raise SourceError(f"Node {major}.x has no Windows {arch} release compatible with REA ({engine})")
    tag = max(candidates, key=version_key)
    version = tag.removeprefix("v")
    if version_key(version) <= version_key(installed):
        if not node_engine_accepts(installed, engine):
            raise SourceError(f"Installed Node {installed} is outside the REA range ({engine})")
        return Release(version, tag=tag, stable_source=source["index"])
    filename = f"node-{tag}-win-{arch}.zip"
    release_root = urljoin(source["index"], f"{tag}/")
    checksums = _read_text(urljoin(release_root, "SHASUMS256.txt"))
    digest = _required_one([
        line.split()[0] for line in checksums.splitlines()
        if len(line.split()) == 2 and line.split()[1].lstrip("*") == filename
    ], f"Node checksum for {filename}")
    return _validated_asset(version, urljoin(release_root, filename), filename, "sha256", digest, None,
                            tag=tag, stable_source=source["index"])


def _github_asset(source: dict, release: dict, version: str) -> Release:
    repository = _github_repository(source["repository"])
    asset = _required_one([
        asset for asset in release["assets"] if re.fullmatch(source["assetPattern"], asset["name"])
    ], f"{repository} asset matching {source['assetPattern']}")
    url = _https(asset["browser_download_url"])
    path = urlsplit(url)
    expected = f"/{repository}/releases/download/{release['tag_name']}/{asset['name']}"
    if path.netloc.lower() != "github.com" or path.path != expected or path.query or path.fragment:
        raise SourceError(f"Asset URL is outside the selected GitHub release: {url}")
    algorithm, _, digest = (asset.get("digest") or "").partition(":")
    if algorithm != "sha256":
        raise SourceError(f"Missing GitHub SHA-256 for {asset['name']}")
    return _validated_asset(version, url, asset["name"], algorithm, digest, asset["size"],
                            tag=release["tag_name"], stable_source=f"https://github.com{expected.rsplit('/', 1)[0]}")


def _js_constant(text: str, name: str, pattern: str) -> str:
    return _required_one(
        re.findall(rf"(?m)^export const {name} = ({pattern});[ \t]*$", text),
        f"REA constant {name}",
    )


def _properties(text: str) -> dict[str, str]:
    pairs = {}
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if separator and key.startswith("application."):
            if key in pairs:
                raise SourceError(f"Duplicate Ghidra property: {key}")
            pairs[key] = value.strip()
    return pairs


def _java_bounds(properties: dict[str, str]) -> tuple[int, int | None]:
    minimum = int(properties["application.java.min"])
    raw_maximum = properties.get("application.java.max")
    maximum = int(raw_maximum) if raw_maximum and raw_maximum != "0" else None
    if minimum <= 0 or (maximum is not None and maximum < minimum):
        raise SourceError("Invalid Ghidra Java version bounds")
    return minimum, maximum


def _ghidra_release(entry: dict, rea_root: Path | None) -> Release:
    source = entry["source"]
    if entry["versionPolicy"]["constraint"] != {"entry": "rea", "provider": "ghidra"}:
        raise SourceError("Ghidra compatibility must use the installed REA provider")
    policy = _installed_file(rea_root, "dist/ghidra/GhidraReleasePolicy.js").read_text(encoding="utf-8")
    verified = _js_constant(policy, "SUPPORTED_GHIDRA_VERSION", r'"[0-9.]+"').strip('"')
    minor_floor = int(_js_constant(policy, "ADMITTED_GHIDRA_MINOR_FLOOR", r"\d+"))
    major = version_key(verified)[0]
    if version_key(verified)[1] < minor_floor:
        raise SourceError("Installed REA Ghidra release policy is inconsistent")
    repository = _github_repository(source["repository"])
    releases = _read_json(f"https://api.github.com/repos/{repository}/releases?per_page=100")
    candidates = []
    for release in releases:
        tag = release["tag_name"]
        version_match = re.fullmatch(rf"Ghidra_({major}\.\d+(?:\.\d+)?)_build", tag)
        if not release["draft"] and not release["prerelease"] and version_match:
            version = version_match[1]
            if version_key(version)[1] >= minor_floor:
                candidates.append((version, release))
    if not candidates:
        raise SourceError(f"No published Ghidra release matches REA's {major}.x line from {major}.{minor_floor}")
    version, data = max(candidates, key=lambda item: version_key(item[0]))
    asset = _github_asset(source, data, version)
    if not re.fullmatch(rf"ghidra_{re.escape(version)}_PUBLIC_\d+\.zip", asset.filename or ""):
        raise SourceError("Ghidra archive version disagrees with its tagged release")
    properties_url = (
        f"https://raw.githubusercontent.com/{repository}/{quote(data['tag_name'], safe='')}/"
        "Ghidra/application.properties"
    )
    properties = _properties(_read_text(properties_url))
    if version_key(properties["application.version"]) != version_key(version):
        raise SourceError("Ghidra tag properties describe a different version")
    minimum, maximum = _java_bounds(properties)
    return Release(
        asset.version, asset.url, asset.filename, asset.digest_algorithm, asset.digest, asset.size,
        tag=asset.tag, java_major=minimum, java_maximum=maximum, stable_source=properties_url,
    )


def _jdk_release(
    entry: dict, installed: str, ghidra_release: Release | None, ghidra_root: Path | None,
) -> Release:
    constraint = entry["versionPolicy"]["constraint"]
    if constraint != {"entry": "ghidra", "metadata": "Ghidra/application.properties",
                      "minimumField": "application.java.min", "maximumField": "application.java.max"}:
        raise SourceError("JDK compatibility must use Ghidra's declared Java bounds")
    if ghidra_release is None:
        properties = _properties(_installed_file(ghidra_root, constraint["metadata"]).read_text(encoding="utf-8"))
        minimum, maximum = _java_bounds(properties)
    else:
        if ghidra_release.java_major is None:
            raise SourceError("Target Ghidra release has no verified Java requirements")
        minimum, maximum = ghidra_release.java_major, ghidra_release.java_maximum
    current_major = version_key(installed)[0]
    if maximum is not None and current_major > maximum:
        raise SourceError(f"Current JDK {current_major} exceeds Ghidra's maximum {maximum}; a downgrade is required")
    major = max(current_major, minimum)
    source = entry["source"]
    query = urlencode({"architecture": source["architecture"], "image_type": source["imageType"],
                       "os": source["os"], "vendor": source["vendor"]})
    url = f"{_https(source['api']).rstrip('/')}/assets/latest/{major}/{source['jvm']}?{query}"
    data = _required_one(_read_json(url), f"Adoptium {major} {source['architecture']} {source['os']} release")
    binary = data["binary"]
    checks = {"architecture": "architecture", "imageType": "image_type", "os": "os", "jvm": "jvm_impl"}
    if any(source[key] != binary[field] for key, field in checks.items()) or data["vendor"] != source["vendor"]:
        raise SourceError("Adoptium release does not match the requested platform, runtime or vendor")
    if not data["release_name"].startswith("jdk-"):
        raise SourceError("Adoptium release lacks a JDK version")
    version = data["release_name"].removeprefix("jdk-")
    if version_key(version)[0] != major:
        raise SourceError("Adoptium release does not match the requested JDK major")
    package = binary["package"]
    filename = package["name"]
    if not filename.endswith(".zip") or not urlsplit(_https(package["link"])).path.endswith("/" + filename):
        raise SourceError("Adoptium package identity does not match its ZIP download")
    mirror = source.get("mirror")
    download = package["link"]
    if mirror is not None:
        download = urljoin(_https(mirror.replace("{major}", str(major))).rstrip("/") + "/", quote(filename))
    return _validated_asset(version, download, filename, "sha256", package["checksum"], package["size"],
                            tag=data["release_name"], java_major=major, stable_source=url)


def _jadx_release(source: dict, rea_root: Path | None) -> Release:
    if source["entry"] != "rea":
        raise SourceError("JADX release must be pinned by the installed REA package")
    path = _installed_file(rea_root, source["metadata"])
    body = _required_one(
        re.findall(r"(?ms)^export const JADX_RELEASE = Object\.freeze\(\{(.*?)^\}\);",
                   path.read_text(encoding="utf-8")),
        f"JADX release record in {path}",
    )

    def field(name: str) -> str:
        return _required_one(re.findall(rf'(?m)^\s*{name}: "([^"\r\n]+)",[ \t]*$', body), f"JADX {name}")

    version = field("version")
    version_key(version)
    filename = f"jadx-headless-mcp-{version}-all.jar"
    repository = _github_repository(source["repository"])
    url = field("url")
    if url != f"https://github.com/{repository}/releases/download/v{version}/{filename}":
        raise SourceError("Installed REA JADX pin disagrees with the configured release source")
    return _validated_asset(version, url, filename, "sha256", field("sha256"), None, stable_source=str(path))


def _adb_release(source: dict) -> Release:
    root = ET.fromstring(_read_text(source["index"]))
    package = _required_one([
        node for node in root.findall(".//{*}remotePackage")
        if node.get("path") == source["package"]
        and node.find("{*}channelRef") is not None
        and node.find("{*}channelRef").get("ref") == "channel-0"
    ], f"stable Android SDK package {source['package']}")
    revision = package.find("{*}revision")
    version = ".".join(revision.findtext(f"{{*}}{field}", default="0") for field in ("major", "minor", "micro"))
    version_key(version)
    archive = _required_one([
        item.find("{*}complete") for item in package.findall("./{*}archives/{*}archive")
        if item.findtext("{*}host-os") == source["os"]
        and item.find("{*}complete") is not None
    ], f"Android SDK complete archive for {source['os']}")
    filename = archive.findtext("{*}url")
    checksum = archive.find("{*}checksum")
    if filename != f"platform-tools_r{version}-win.zip":
        raise SourceError("Android SDK archive name disagrees with the declared Windows Platform-Tools revision")
    return _validated_asset(
        version, urljoin(source["index"], filename), filename, checksum.attrib["type"],
        checksum.text, int(archive.findtext("{*}size")), stable_source=source["index"],
    )


def _apktool_release(source: dict) -> Release:
    repository = _github_repository(source["repository"])
    release = _read_json(f"https://api.github.com/repos/{repository}/releases/latest")
    if release["draft"] or release["prerelease"]:
        raise SourceError("GitHub did not return a stable Apktool release")
    version = release["tag_name"].removeprefix("v")
    version_key(version)
    asset = _github_asset(source, release, version)
    if asset.filename != f"apktool_{version}.jar":
        raise SourceError("Apktool archive version disagrees with its tagged release")
    return asset
