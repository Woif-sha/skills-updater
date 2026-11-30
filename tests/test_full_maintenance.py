import io
import json
import subprocess
import threading
import time
import unittest
import zipfile
from concurrent.futures import as_completed
from contextlib import redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import agent_skill_updater as skill, maintain_all, mcp_transfer, skill_batch


class FullMaintenanceTests(unittest.TestCase):
    def test_lanes_overlap_and_summary_reports_live_state(self):
        started = threading.Barrier(2, timeout=4)

        def child(lane, _command, events):
            started.wait()
            if lane == "software":
                events.put((lane, {"phase": "download_progress", "name": "ghidra", "bytes_downloaded": 2}))
            time.sleep(0.08)
            events.put((lane, {"phase": "lane_result", "rows": [{"name": lane, "status": "up_to_date"}]}))

        with patch.object(maintain_all, "watch_child", side_effect=child), patch.object(
            maintain_all, "STATUS_INTERVAL", 0.02,
        ), patch.object(maintain_all, "publish_results") as publish, redirect_stderr(io.StringIO()) as stderr:
            result = maintain_all.maintain("check")

        self.assertEqual(set(result), {"skills", "software"})
        self.assertIn('"maintenance_progress"', stderr.getvalue())
        self.assertIn('"bytes_downloaded": 2', stderr.getvalue())
        publish.assert_called_once_with(result["skills"])

    def test_skill_registry_publishes_after_rea_while_codegraph_is_running(self):
        published = threading.Event()

        def child(lane, _command, events):
            if lane == "software":
                events.put((lane, {"phase": "software_result", "name": "rea", "status": "up_to_date"}))
                self.assertTrue(published.wait(4))
            events.put((lane, {"phase": "lane_result", "rows": [{"name": lane, "status": "up_to_date"}]}))

        with patch.object(maintain_all, "watch_child", side_effect=child), patch.object(
            maintain_all, "publish_results", side_effect=lambda _rows: published.set(),
        ) as publish, redirect_stderr(io.StringIO()):
            result = maintain_all.maintain("update")
        publish.assert_called_once_with(result["skills"])

    def test_inconclusive_source_releases_slot_and_shares_success(self):
        bad = "https://github.com/example/bad"
        good = "https://github.com/example/good"
        commit = "a" * 40
        calls = []

        def probe(url):
            calls.append(url)
            if url == bad and calls.count(bad) == 1:
                raise skill.TransientSkillSourceError("temporary connection failure")
            return commit

        items = [(name, {"repoUrl": url, "updateMode": "snapshot"})
                 for name, url in (("first", bad), ("same", bad), ("healthy", good))]
        with patch.object(skill, "_fetch_remote_commit_sha", side_effect=probe), patch.object(
            skill_batch, "time", wraps=time,
        ) as clock:
            now = [0.0]
            clock.monotonic.side_effect = lambda: now[0]
            clock.sleep.side_effect = lambda seconds: now.__setitem__(0, now[0] + seconds)
            results = skill_batch.batch_items(
                items, lambda _name, entry: skill.fetch_remote_commit_sha(entry["repoUrl"]), workers=1,
            )

        self.assertEqual(calls, [bad, good, bad])
        self.assertEqual(results, {"healthy": commit, "first": commit, "same": commit})

    def test_same_revision_is_downloaded_once_and_each_subpath_is_validated(self):
        commit = "b" * 40
        with TemporaryDirectory() as workspace:
            root = Path(workspace)
            items = [(name, {"repoUrl": "https://github.com/example/skills", "updateMode": "snapshot"})
                     for name in ("first", "second")]

            def archive(_url, destination):
                with zipfile.ZipFile(destination, "w") as payload:
                    for name, _ in items:
                        payload.writestr(f"skills-{commit}/{name}/SKILL.md", name)

            def read(name, _entry):
                extracted = skill._download_repo_archive("example", "skills", commit, root / name,
                                                         payload_subpath=name)
                return (extracted / name / "SKILL.md").read_text()

            with patch.object(skill, "_fetch_archive", side_effect=archive) as fetch:
                result = skill_batch.batch_items(items, read)
        self.assertEqual(result, {"first": "first", "second": "second"})
        fetch.assert_called_once()

    def test_same_source_skills_share_the_request_without_serializing_the_updates(self):
        repo = "https://github.com/example/skills"
        other = "https://github.com/example/other"
        commit = "c" * 40
        healthy_reached = threading.Event()
        second_applied = threading.Event()

        def fetch(url):
            if url == repo:
                self.assertTrue(healthy_reached.wait(4))
            return commit

        def process(name, entry):
            if name == "other":
                healthy_reached.set()
            revision = skill.fetch_remote_commit_sha(entry["repoUrl"])
            if name == "first":
                self.assertTrue(second_applied.wait(4))
            elif name == "second":
                second_applied.set()
            return revision

        items = [(name, {"repoUrl": url, "updateMode": "snapshot"})
                 for name, url in (("first", repo), ("second", repo), ("other", other))]
        with patch.object(skill, "_fetch_remote_commit_sha", side_effect=fetch) as requests:
            results = skill_batch.batch_items(items, process, workers=2)
        self.assertEqual(results, {name: commit for name, _ in items})
        self.assertCountEqual([call.args[0] for call in requests.call_args_list], [repo, other])

    def test_timeout_has_bounded_git_attempt_and_remains_retryable(self):
        with patch.object(skill.subprocess, "run", side_effect=subprocess.TimeoutExpired(["git"], 30)) as git:
            with self.assertRaisesRegex(skill.TransientSkillSourceError, "timed out"):
                skill.fetch_remote_commit_sha("https://github.com/example/skills")
        self.assertEqual(git.call_args.kwargs["timeout"], 30)
        self.assertEqual(git.call_args.kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")

    def test_rolling_slots_refill_and_failed_package_does_not_stop_other_packages(self):
        initial = threading.Barrier(4, timeout=4)
        refill = threading.Event()
        release_slow = threading.Event()
        assets = [mcp_transfer.Asset(str(i), f"https://example.test/{i}.zip", f"{i}.zip",
                                    "sha256", "0" * 64) for i in range(5)]

        def download(_curl, asset, ready, _workers, _event, stop):
            if asset.name != "4":
                initial.wait()
            if asset.name == "0":
                self.assertTrue(release_slow.wait(4))
            if asset.name in {"2", "3"}:
                self.assertTrue(refill.wait(4))
            if asset.name == "1":
                raise mcp_transfer.TransferError("bad digest")
            if asset.name == "4":
                refill.set()
                self.assertFalse(stop.is_set())
            return ready / asset.filename

        with TemporaryDirectory() as workspace, patch.object(mcp_transfer, "_download", side_effect=download):
            with mcp_transfer.stream_assets(assets, Path(workspace), 64, 4, lambda *_a, **_kw: None) as jobs:
                seen = {}
                for task in as_completed(jobs):
                    name = jobs[task]
                    try:
                        seen[name] = task.result()
                    except mcp_transfer.TransferError:
                        self.assertEqual(name, "1")
                    if name == "4":
                        self.assertNotIn("0", seen)
                        release_slow.set()
        self.assertEqual(set(seen), {"0", "2", "3", "4"})


if __name__ == "__main__":
    unittest.main()
