"""Release identity and compatibility tests for MCP maintenance sources."""

import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError
from scripts import mcp_sources as sources

from scripts.mcp_sources import Release, SourceError, node_engine_accepts, resolve_release, version_key


def entry(source_type, version_mode, **source):
    return {"source": {"type": source_type, **source}, "versionPolicy": {"mode": version_mode}}


class McpSourcesTests(unittest.TestCase):
    def test_github_limit_retries_same_request_after_server_cooldown(self):
        url = "https://api.github.com/repos/example/pkg/releases/latest"
        denied = HTTPError(url, 403, "rate limited", {"X-RateLimit-Remaining": "0",
                                                    "X-RateLimit-Reset": "1020"}, io.BytesIO())
        response = MagicMock()
        response.geturl.return_value = url
        response.read.return_value = b"{}"
        response.__enter__.return_value = response
        report = Mock()
        with patch.object(sources, "urlopen", side_effect=[denied, response]) as requests, patch.object(
            sources.time, "time", return_value=1000,
        ), patch.object(sources.time, "sleep") as pause:
            self.assertEqual(sources._read_text(url, on_retry=report), "{}")
        self.assertEqual(requests.call_count, 2)
        self.assertIs(requests.call_args_list[0].args[0], requests.call_args_list[1].args[0])
        pause.assert_called_once_with(21)
        report.assert_called_once_with(attempt=2, retry_in_seconds=21, error_message=str(denied))

    def test_github_secondary_limit_uses_retry_after_and_stops_after_four_attempts(self):
        url = "https://api.github.com/repos/example/pkg/releases/latest"
        replies = [HTTPError(url, 403, "secondary rate limit", {"Retry-After": "7"}, io.BytesIO())
                   for _ in range(4)]
        with patch.object(sources, "urlopen", side_effect=replies) as requests, patch.object(
            sources.time, "sleep",
        ) as pause, self.assertRaisesRegex(SourceError, "after 4 attempt"):
            sources._read_text(url)
        self.assertEqual(requests.call_count, 4)
        self.assertEqual([call.args[0] for call in pause.call_args_list], [7, 7, 7])

    def test_definitive_denial_and_over_budget_rate_limit_do_not_spin(self):
        url = "https://api.github.com/repos/example/pkg/releases/latest"
        for code, headers, body, error in [
            (403, {}, b"access denied", "after 1 attempt"),
            (429, {"Retry-After": "1800"}, b"rate limit", "above the remaining retry budget"),
        ]:
            with self.subTest(code=code):
                reply = HTTPError(url, code, "request refused", headers, io.BytesIO(body))
                with patch.object(sources, "urlopen", side_effect=reply) as request, patch.object(
                    sources.time, "sleep",
                ) as pause, self.assertRaisesRegex(SourceError, error):
                    sources._read_text(url)
                request.assert_called_once()
                pause.assert_not_called()

    def test_node_range_rejects_an_unparsed_alternative(self):
        engine = "^22.23.4 || ^24.22.1 || >=26.12.1"
        self.assertTrue(node_engine_accepts("v22.23.5", engine))
        self.assertTrue(node_engine_accepts("26.12.1", engine))
        self.assertFalse(node_engine_accepts("22.23.3", engine))
        self.assertFalse(node_engine_accepts("24.22.0", engine))
        self.assertGreater(version_key("25.0.5.1+2"), version_key("25.0.5.1+1"))
        self.assertGreater(version_key("25.0.5.1+1"), version_key("25.0.5+99"))
        with self.assertRaisesRegex(SourceError, "Unsupported Node engine constraint"):
            node_engine_accepts("22.23.5", "^22.23.4 || invalid")

    def test_npm_checks_remote_repository_identity(self):
        entries = {"rea": entry("npm", "latest-stable", package="rea-agents", repository="https://github.com/morluto/rea")}
        metadata = {"name": "rea-agents", "version": "7.0.0", "engines": {"node": "^22.23.4"},
                    "repository": {"url": "git+https://github.com/morluto/rea.git"}}
        with patch("scripts.mcp_sources._read_json", return_value=metadata) as lookup:
            release = resolve_release("rea", entries, "6.0.0")
            self.assertEqual(release.node_engine, "^22.23.4")
            lookup.assert_called_once_with("https://registry.npmmirror.com/rea-agents/latest", on_retry=None)
        metadata["repository"]["url"] = "git+https://github.com/example/rea.git"
        with patch("scripts.mcp_sources._read_json", return_value=metadata), self.assertRaisesRegex(
            SourceError, "npm release identity",
        ):
            resolve_release("rea", entries, "6.0.0")

    def test_ghidra_chooses_the_admitted_release_line_and_verifies_tag_metadata(self):
        repository = "NationalSecurityAgency/ghidra"
        configured = entry("github-releases", "latest-compatible-stable", repository=repository,
                           assetPattern=r"^ghidra_[0-9.]+_PUBLIC_[0-9]+\.zip$")
        configured["versionPolicy"]["constraint"] = {"entry": "rea", "provider": "ghidra"}

        def github_release(version, prerelease=False):
            tag = f"Ghidra_{version}_build"
            name = f"ghidra_{version}_PUBLIC_20261016.zip"
            return {
                "tag_name": tag, "draft": False, "prerelease": prerelease,
                "assets": [{"name": name, "digest": "sha256:" + "a" * 64, "size": 100,
                            "browser_download_url": f"https://github.com/{repository}/releases/download/{tag}/{name}"}],
            }

        with TemporaryDirectory() as directory:
            root = Path(directory)
            module = root / "dist/ghidra/GhidraReleasePolicy.js"
            module.parent.mkdir(parents=True)
            module.write_text(
                'export const SUPPORTED_GHIDRA_VERSION = "12.2";\nexport const ADMITTED_GHIDRA_MINOR_FLOOR = 2;\n',
                encoding="utf-8",
            )
            releases = [github_release("13.0"), github_release("12.9", True),
                        github_release("12.2"), github_release("12.1.4")]
            with patch("scripts.mcp_sources._read_json", return_value=releases), patch(
                "scripts.mcp_sources._read_text",
                return_value="application.version=12.2\napplication.java.min=25\napplication.java.max=\n",
            ) as properties:
                release = resolve_release("ghidra", {"ghidra": configured}, "12.1.4", rea_root=root)
                self.assertEqual((release.version, release.java_major, release.digest), ("12.2", 25, "a" * 64))
                properties.assert_called_once_with(
                    f"https://raw.githubusercontent.com/{repository}/Ghidra_12.2_build/Ghidra/application.properties"
                )
            releases[2]["assets"][0]["digest"] = None
            with patch("scripts.mcp_sources._read_json", return_value=releases), self.assertRaisesRegex(
                SourceError, "Missing GitHub SHA-256",
            ):
                resolve_release("ghidra", {"ghidra": configured}, "12.1.4", rea_root=root)

    def test_adoptium_selects_official_release_identity_with_configured_mirror(self):
        configured = entry("adoptium", "latest-patch-on-required-major", api="https://api.adoptium.net/v3/",
                           vendor="eclipse", os="windows", architecture="x64", imageType="jdk", jvm="hotspot",
                           mirror="https://mirrors.tuna.tsinghua.edu.cn/Adoptium/{major}/jdk/x64/windows/")
        configured["versionPolicy"]["constraint"] = {
            "entry": "ghidra", "metadata": "Ghidra/application.properties",
            "minimumField": "application.java.min", "maximumField": "application.java.max",
        }
        filename = "OpenJDK25U-jdk_x64_windows_hotspot_25.0.5.1_2.zip"
        metadata = [{"vendor": "eclipse", "release_name": "jdk-25.0.5.1+2",
                     "version": {"semver": "25.0.5+100000002.0.LTS"}, "binary": {
                         "architecture": "x64", "image_type": "jdk", "os": "windows", "jvm_impl": "hotspot",
                         "package": {"name": filename, "size": 100, "checksum": "b" * 64,
                                     "link": f"https://github.com/adoptium/temurin25-binaries/{filename}"},
                     }}]
        with patch("scripts.mcp_sources._read_json", return_value=metadata) as lookup:
            release = resolve_release("jdk", {"jdk": configured}, "21.0.12.1+1",
                                      ghidra_release=Release("12.2", java_major=25))
            self.assertEqual(release.version, "25.0.5.1+2")
            self.assertEqual(release.url, configured["source"]["mirror"].format(major=25) + filename)
            self.assertEqual(release.digest, "b" * 64)
            self.assertIn("/assets/latest/25/hotspot?", lookup.call_args.args[0])

    def test_jadx_requires_the_exact_local_rea_pin(self):
        repository = "1013503897/jadx-headless-mcp"
        configured = entry("rea-release-metadata", "pinned-by-rea", entry="rea",
                           metadata="dist/android/JadxRelease.js", repository=repository)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            module = root / "dist/android/JadxRelease.js"
            module.parent.mkdir(parents=True)
            release_line = f"https://github.com/{repository}/releases/download/v0.8.0/jadx-headless-mcp-0.8.0-all.jar"
            content = (
                'export const JADX_RELEASE = Object.freeze({\n'
                f'    version: "0.8.0",\n    sha256: "{"a" * 64}",\n    url: "{release_line}",\n'
                '});\n'
            )
            module.write_text(content, encoding="utf-8")
            release = resolve_release("jadx", {"jadx": configured}, "0.7.1", rea_root=root)
            self.assertEqual((release.version, release.url), ("0.8.0", release_line))
            module.write_text(content.replace(repository, "another/engine"), encoding="utf-8")
            with self.assertRaisesRegex(SourceError, "disagrees with the configured release source"):
                resolve_release("jadx", {"jadx": configured}, "0.7.1", rea_root=root)

    def test_platform_tools_only_accepts_the_stable_windows_archive(self):
        index = "https://dl.google.com/android/repository/repository2-3.xml"
        configured = entry("android-sdk-repository", "latest-stable", index=index, package="platform-tools", os="windows")
        metadata = f"""
        <repo><remotePackage path="platform-tools"><revision><major>37</major><minor>0</minor><micro>3</micro></revision>
        <channelRef ref="channel-0"/><archives><archive><host-os>windows</host-os>
        <complete><url>platform-tools_r37.0.3-win.zip</url><checksum type="sha1">{"a" * 40}</checksum>
        <size>123</size></complete></archive></archives></remotePackage></repo>
        """
        with patch("scripts.mcp_sources._read_text", return_value=metadata):
            release = resolve_release("adb", {"adb": configured}, "1.0.40")
            self.assertEqual(release.version, "37.0.3")
            self.assertEqual(release.digest_algorithm, "sha1")
            self.assertEqual(release.url, index.rsplit("/", 1)[0] + "/platform-tools_r37.0.3-win.zip")
