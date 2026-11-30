import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock


class SkillsRegistryTests(unittest.TestCase):
    def _updater_checkout(self, root):
        from scripts.sync_skills_registry import UPDATER_REPOSITORY

        checkout = root / "skills-updater"
        checkout.mkdir()

        def git(*arguments):
            return subprocess.run(
                ["git", "-C", str(checkout), *arguments], check=True, capture_output=True,
                text=True, timeout=5,
            ).stdout.strip()

        git("init", "-b", "main")
        (checkout / "SKILL.md").write_text("---\nname: skills-updater\n---\n", encoding="utf-8")
        (checkout / ".gitignore").write_text(".openskills.json\n", encoding="utf-8")
        git("add", "SKILL.md", ".gitignore")
        git("-c", "user.name=Updater Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "Install updater")
        head = git("rev-parse", "HEAD")
        git("remote", "add", "origin", UPDATER_REPOSITORY + ".git")
        git("update-ref", "refs/remotes/origin/main", head)
        git("branch", "--set-upstream-to=origin/main")
        return checkout, head

    def test_init_self_records_checkout_and_refreshes_registry(self):
        from scripts import sync_skills_registry as command

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout, head = self._updater_checkout(root)
            script = str(checkout / "scripts" / "sync_skills_registry.py")
            with mock.patch.object(command, "__file__", script), mock.patch.object(
                command, "get_agent_skills_dir", return_value=root,
            ), mock.patch.object(sys, "argv", [script, "--init-self", "--json"]), redirect_stdout(io.StringIO()) as output:
                command.main()

            metadata = json.loads((checkout / ".openskills.json").read_text(encoding="utf-8"))
            entry = json.loads(output.getvalue())["entries"]["skills-updater"]
            self.assertEqual(metadata["installedBaseVersion"], head)
            self.assertEqual(metadata["repoUrl"], command.UPDATER_REPOSITORY)
            self.assertEqual(entry["installedBaseVersion"], head)
            self.assertEqual(entry["updateMode"], "git-worktree")
            self.assertTrue((root / ".skills-list.json").is_file())

    def test_init_self_preserves_existing_metadata_and_refuses_dirty_checkout(self):
        from scripts import sync_skills_registry as command

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout, _ = self._updater_checkout(root)
            metadata = checkout / ".openskills.json"
            (checkout / "SKILL.md").write_text("---\nname: skills-updater\n---\nLocal change\n", encoding="utf-8")
            with mock.patch.object(command, "__file__", str(checkout / "scripts" / "sync_skills_registry.py")):
                with self.assertRaisesRegex(command.AgentSkillUpdaterError, "clean checkout"):
                    command.initialize_self(root)
                self.assertFalse(metadata.exists())
                existing = b'{"source":"skills-updater","sourceType":"local","updatePolicy":"local-only"}\n'
                metadata.write_bytes(existing)
                command.initialize_self(root)
                self.assertEqual(metadata.read_bytes(), existing)

    @unittest.skipUnless(sys.version_info >= (3, 11), "REA inventory uses the MCP runtime")
    def test_rea_bundle_records_owner_and_detects_drift_without_git(self):
        from scripts.check_updates import _entry_to_skill_info
        from scripts.skills_registry import load_registry, sync_registry
        from scripts.update_agent_skills import _process_entry, publish_results

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            name = "reverse-engineer-anything"
            skill = root / name
            package = root / ".rea-package"
            bundle = package / "skills" / name
            metadata = {"source": "morluto/rea", "sourceType": "rea-bundled",
                        "repoUrl": "https://github.com/morluto/rea", "subpath": f".agents/skills/{name}"}
            for folder in (skill, bundle):
                (folder / "references").mkdir(parents=True)
                (folder / "SKILL.md").write_text(
                    f'---\nname: {name}\nmetadata:\n  version: "63"\n---\n# REA\n', encoding="utf-8",
                )
                (folder / "references/guide.md").write_text("bundle guide", encoding="utf-8")
            control = skill / ".openskills.json"
            control.write_text(json.dumps(metadata), encoding="utf-8")
            (skill / "SKILL.md.rea.backup").write_text("local backup", encoding="utf-8")

            (package / "package.json").write_text(json.dumps({
                "name": "rea-agents", "repository": metadata["repoUrl"], "version": "7.0.0",
            }), encoding="utf-8")
            launcher = package / "scripts/rea.mjs"
            launcher.parent.mkdir()
            launcher.touch()
            config = root / ".client.json"
            config.write_text(json.dumps({"servers": {"rea": {
                "command": sys.executable, "args": [str(launcher), "mcp"],
            }}}), encoding="utf-8")
            (root / ".mcp-list.json").write_text(json.dumps({"version": 1, "entries": {"rea": {
                "source": {"package": "rea-agents", "repository": metadata["repoUrl"]},
                "installation": {"registeredLauncher": "codex"},
                "clients": {"codex": {"path": str(config), "serverKey": "servers.rea"}},
            }}}), encoding="utf-8")

            with mock.patch("scripts.check_updates.fetch_source_remote_version") as check_git, mock.patch(
                "scripts.update_agent_skills.fetch_source_remote_observation",
            ) as update_git:
                registry = sync_registry(root)
                entry = registry["entries"][name]
                self.assertEqual(entry["repoUrl"], metadata["repoUrl"])
                self.assertEqual(entry["subpath"], metadata["subpath"])
                self.assertEqual(entry["packageVersion"], "7.0.0")
                self.assertEqual(entry["localVersion"], "63")
                self.assertEqual(entry["bundledVersion"], "63")
                self.assertIsNone(entry["installedBaseVersion"])
                self.assertEqual(_entry_to_skill_info(entry).status.value, "up_to_date")
                result = _process_entry(name, entry, check_only=False)
                self.assertEqual((result["status"], result["applied"]), ("up_to_date", False))

                result.update(status="error", local_version="62", error_message="pre-update observation")
                with mock.patch("scripts.update_agent_skills.sync_registry", return_value=registry):
                    publish_results([result])
                self.assertEqual((result["status"], result["local_version"]), ("up_to_date", "63"))
                self.assertEqual(load_registry(root)["entries"][name]["lastStatus"], "up_to_date")

                (skill / "references/guide.md").write_text("locally edited guide", encoding="utf-8")
                entry = sync_registry(root)["entries"][name]
                self.assertEqual(_entry_to_skill_info(entry).status.value, "error")
                result = _process_entry(name, entry, check_only=False)
                self.assertEqual(result["status"], "error")
                self.assertIn("guide.md", result["error_message"])

                metadata["updatePolicy"] = "local-only"
                control.write_text(json.dumps(metadata), encoding="utf-8")
                config.unlink()
                entry = sync_registry(root)["entries"][name]
                self.assertEqual(_entry_to_skill_info(entry).status.value, "local_only")
                self.assertEqual(_process_entry(name, entry, check_only=False)["action"], "skipped_local")
                check_git.assert_not_called()
                update_git.assert_not_called()

    def test_load_registry_rejects_unsupported_or_incomplete_schema(self):
        from scripts.agent_skill_updater import AgentSkillUpdaterError
        from scripts.skills_registry import REGISTRY_FILENAME, load_registry

        invalid_payloads = (
            {"version": 1, "entries": {}},
            {"version": 2},
        )
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                with tempfile.TemporaryDirectory() as temp_dir:
                    root = Path(temp_dir)
                    (root / REGISTRY_FILENAME).write_text(
                        json.dumps(payload),
                        encoding="utf-8",
                    )
                    with self.assertRaises(AgentSkillUpdaterError):
                        load_registry(root)

    def test_sync_registry_detects_superpowers_as_skill_pack(self):
        from scripts.skills_registry import sync_registry

        with tempfile.TemporaryDirectory() as temp_dir:
            skills_root = Path(temp_dir)
            pack_dir = skills_root / "superpowers"
            (pack_dir / "skills").mkdir(parents=True)
            (pack_dir / ".git").mkdir()
            (pack_dir / ".openskills.json").write_text(
                json.dumps(
                    {
                        "source": "obra/superpowers",
                        "sourceType": "git-pack",
                        "repoUrl": "https://github.com/obra/superpowers",
                        "subpath": ".",
                        "installedBaseVersion": "abc123def456",
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch("scripts.skills_registry.get_git_remote_url", return_value="https://github.com/obra/superpowers"):
                with mock.patch("scripts.skills_registry.get_git_head_commit", return_value="abc123def456"):
                    registry = sync_registry(skills_root)

        entry = registry["entries"]["superpowers"]
        self.assertEqual(entry["entryType"], "skill-pack")
        self.assertEqual(entry["repoUrl"], "https://github.com/obra/superpowers")
        self.assertEqual(entry["localVersion"], "abc123def456")
        self.assertTrue(entry["managed"])

    def test_skill_pack_origin_mismatch_fails_closed(self):
        from scripts.skills_registry import sync_registry

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pack_dir = root / "pack"
            (pack_dir / "skills").mkdir(parents=True)
            (pack_dir / ".git").mkdir()
            (pack_dir / ".openskills.json").write_text(
                json.dumps(
                    {
                        "source": "example/expected",
                        "sourceType": "git-pack",
                        "repoUrl": "https://github.com/example/expected",
                        "subpath": ".",
                        "installedBaseVersion": "a" * 40,
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch(
                "scripts.skills_registry.get_git_remote_url",
                return_value="https://github.com/example/changed",
            ):
                with mock.patch(
                    "scripts.skills_registry.get_git_head_commit",
                    return_value="a" * 40,
                ):
                    entry = sync_registry(root)["entries"]["pack"]

        self.assertIn("origin and .openskills.json repoUrl differ", entry["metadataError"])
        self.assertFalse(entry["managed"])
        self.assertNotIn("autoUpdate", entry)

    def test_skill_pack_missing_provenance_fails_closed_without_inference(self):
        from scripts.skills_registry import sync_registry

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pack_dir = root / "pack"
            (pack_dir / "skills").mkdir(parents=True)
            (pack_dir / ".git").mkdir()
            (pack_dir / ".openskills.json").write_text(
                json.dumps({"installedBaseVersion": "a" * 40}),
                encoding="utf-8",
            )
            with mock.patch(
                "scripts.skills_registry.get_git_remote_url",
                return_value="https://github.com/example/pack",
            ):
                with mock.patch(
                    "scripts.skills_registry.get_git_head_commit",
                    return_value="a" * 40,
                ):
                    entry = sync_registry(root)["entries"]["pack"]

        self.assertFalse(entry["managed"])
        self.assertIsNone(entry["repoUrl"])
        self.assertIsNone(entry["source"])
        self.assertIsNone(entry["sourceType"])
        self.assertIn("source", entry["metadataError"])
        self.assertIn("repoUrl", entry["metadataError"])
        self.assertIn("subpath", entry["metadataError"])

    def test_sync_registry_does_not_infer_source_from_skill_name(self):
        from scripts.skills_registry import sync_registry

        with tempfile.TemporaryDirectory() as temp_dir:
            skills_root = Path(temp_dir)
            skill_dir = skills_root / "skill-creator"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text("---\nname: skill-creator\n---\n", encoding="utf-8")

            registry = sync_registry(skills_root)

        entry = registry["entries"]["skill-creator"]
        self.assertEqual(entry["entryType"], "single-skill")
        self.assertIsNone(entry["repoUrl"])
        self.assertIsNone(entry["sourceType"])
        self.assertIsNone(entry["subpath"])
        self.assertEqual(entry["updateMode"], "unmanaged")
        self.assertFalse(entry["managed"])

    def test_sync_registry_removes_deleted_entries(self):
        from scripts.skills_registry import REGISTRY_FILENAME, sync_registry

        with tempfile.TemporaryDirectory() as temp_dir:
            skills_root = Path(temp_dir)
            registry_path = skills_root / REGISTRY_FILENAME
            registry_path.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "entries": {
                            "ghost-skill": {
                                "name": "ghost-skill",
                                "entryType": "single-skill",
                                "path": str(skills_root / "ghost-skill"),
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            registry = sync_registry(skills_root)

        self.assertNotIn("ghost-skill", registry["entries"])

    def test_sync_registry_marks_metadata_free_skill_unmanaged(self):
        from scripts.skills_registry import sync_registry

        with tempfile.TemporaryDirectory() as temp_dir:
            skills_root = Path(temp_dir)
            skill_dir = skills_root / "skills-updater"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text("---\nname: skills-updater\n---\n", encoding="utf-8")

            registry = sync_registry(skills_root)

        entry = registry["entries"]["skills-updater"]
        self.assertEqual(entry["entryType"], "single-skill")
        self.assertIsNone(entry["repoUrl"])
        self.assertIsNone(entry["sourceType"])
        self.assertEqual(entry["updateMode"], "unmanaged")
        self.assertFalse(entry["managed"])
        self.assertNotIn("autoUpdate", entry)

    def test_sync_registry_does_not_restore_deleted_provenance_from_cache(self):
        from scripts.skills_registry import REGISTRY_FILENAME, sync_registry

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            skill_dir = root / "demo"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text("demo\n", encoding="utf-8")
            (skill_dir / ".openskills.json").write_text(
                json.dumps(
                    {
                        "sourceType": "git",
                        "installedBaseVersion": "a" * 40,
                    }
                ),
                encoding="utf-8",
            )
            (root / REGISTRY_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 2,
                        "entries": {
                            "demo": {
                                "name": "demo",
                                "repoUrl": "https://github.com/example/old",
                                "source": "example/old",
                                "sourceType": "git",
                                "subpath": "skills/demo",
                                "remoteVersion": "b" * 40,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            entry = sync_registry(root)["entries"]["demo"]

        self.assertIsNone(entry["repoUrl"])
        self.assertIsNone(entry["remoteVersion"])
        self.assertFalse(entry["managed"])
        self.assertIn("repoUrl is required", entry["metadataError"])

    def test_registry_lock_rejects_a_second_writer(self):
        from scripts.agent_skill_updater import AgentSkillUpdaterError
        from scripts.skills_registry import registry_update_lock, sync_registry

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with registry_update_lock(root):
                with self.assertRaisesRegex(AgentSkillUpdaterError, "already being updated"):
                    sync_registry(root)

    def test_registry_field_merge_preserves_concurrent_and_unrelated_data(self):
        from scripts.skills_registry import REGISTRY_FILENAME, update_registry_entries

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            registry_path = root / REGISTRY_FILENAME
            registry_path.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "concurrentTopLevel": "keep",
                        "entries": {
                            "demo": {
                                "name": "demo",
                                "localVersion": "b" * 40,
                                "concurrentField": "keep",
                            },
                            "other": {"name": "other", "value": "keep"},
                        },
                    }
                ),
                encoding="utf-8",
            )

            registry = update_registry_entries(
                {"demo": {"remoteVersion": "c" * 40, "lastStatus": "up_to_date"}},
                root,
            )

        self.assertEqual(registry["concurrentTopLevel"], "keep")
        self.assertEqual(registry["entries"]["demo"]["localVersion"], "b" * 40)
        self.assertEqual(registry["entries"]["demo"]["concurrentField"], "keep")
        self.assertEqual(registry["entries"]["other"]["value"], "keep")


if __name__ == "__main__":
    unittest.main()
