"""MCP maintenance contract tests through the CLI and install transaction."""

from __future__ import annotations

import hashlib
import io
import json
from contextlib import ExitStack, redirect_stderr
import subprocess
import sys
import threading
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from maintain_mcp import (
    MaintenanceError, Plan, apply_dependencies, apply_server, compare, dependency_scope,
    maintain_software, new_run, result,
)
from mcp_install import UpdateRun, cleanup, install_dependencies
from mcp_local import Client, load_clients
from mcp_sources import Release
from mcp_transfer import IdmDownload


class McpMaintenanceTests(unittest.TestCase):
    def run_cli(self, path, *arguments):
        completed = subprocess.run(
            [sys.executable, str(SCRIPTS / "maintain_mcp.py"), *arguments,
             "--registry", str(path), "--json"],
            encoding="utf-8", capture_output=True, timeout=15,
        )
        return completed.returncode, json.loads(completed.stdout)

    def test_check_does_not_create_state_with_missing_registry(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            code, rows = self.run_cli(root / ".mcp-list.json", "check")
            self.assertEqual(code, 0)
            self.assertEqual(rows[0]["status"], "skipped")
            self.assertEqual(list(root.iterdir()), [])

    def test_invalid_registry_is_a_json_error_and_does_not_modify_list(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / ".mcp-list.json"
            raw = '{"version":1,"version":1,"entries":{}}'
            path.write_text(raw, encoding="utf-8")
            code, rows = self.run_cli(path, "check")
            self.assertEqual(code, 1)
            self.assertEqual(rows[0]["status"], "error")
            self.assertIn("Duplicate JSON key", rows[0]["error_message"])
            self.assertEqual(path.read_text(encoding="utf-8"), raw)

    def test_idm_registry_requires_absolute_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / ".mcp-list.json"
            config = {"version": 1, "entries": {}, "download": {
                "idm": {"executable": "IDMan.exe", "cache": str(root)},
            }}
            path.write_text(json.dumps(config), encoding="utf-8")
            code, rows = self.run_cli(path, "check")
            self.assertEqual(code, 1)
            self.assertIn("download.idm requires absolute", rows[0]["error_message"])

            config["download"]["idm"]["executable"] = str(root / "IDMan.exe")
            path.write_text(json.dumps(config), encoding="utf-8")
            self.assertEqual(self.run_cli(path, "check"), (0, []))
            self.assertEqual(list(root.iterdir()), [path])

    def test_full_scope_rejects_dependency_cycle(self):
        entries = {"rea": {"dependencies": ["jdk"]}, "jdk": {"dependencies": ["rea"]}}
        with self.assertRaisesRegex(MaintenanceError, "Dependency cycle"):
            dependency_scope(entries, None)

    def test_routine_maintenance_skips_rea_dependencies(self):
        entries = {"rea": {"dependencies": ["node", "ghidra"]}, "codegraph": {},
                   "node": {}, "ghidra": {"dependencies": ["jdk"]}, "jdk": {}}
        self.assertEqual(dependency_scope(entries, None), {"rea", "codegraph"})
        self.assertEqual(dependency_scope(entries, "rea"), {"rea"})
        self.assertEqual(dependency_scope(entries, "ghidra"), {"ghidra", "jdk"})
        with tempfile.TemporaryDirectory() as temporary, redirect_stderr(io.StringIO()), patch(
            "maintain_mcp.server_installation", side_effect=lambda name, _entry: SimpleNamespace(
                version="1.0.0", package=Path(temporary) / name,
            ),
        ), patch("maintain_mcp.resolve_release", return_value=Release("1.0.0")) as resolve, patch(
            "maintain_mcp.dependency_installation",
        ) as dependency, patch("maintain_mcp.verify_mcp") as verify:
            root = Path(temporary)
            rows = maintain_software(entries, dependency_scope(entries, None), root / ".mcp-list.json",
                                     root / "maintenance", 64, 4)
            self.assertFalse((root / "maintenance").exists())
        self.assertEqual([(row["name"], row["status"]) for row in rows],
                         [("rea", "up_to_date"), ("codegraph", "up_to_date")])
        self.assertEqual({call.args[0] for call in resolve.call_args_list}, {"rea", "codegraph"})
        dependency.assert_not_called()
        verify.assert_called_once()

    def test_codegraph_applies_while_rea_release_probe_is_blocked(self):
        codegraph_applied = threading.Event()
        entries = {"rea": {}, "codegraph": {}}

        def release(name, *_args, **_kwargs):
            if name == "rea":
                self.assertTrue(codegraph_applied.wait(4))
                raise MaintenanceError("REA release query failed")
            return Release("2.0.0")

        def apply(name, _entries, plan, *_paths):
            self.assertEqual(name, "codegraph")
            plan.rows[name].update(status="up_to_date", applied=True)
            codegraph_applied.set()

        with tempfile.TemporaryDirectory() as temporary, redirect_stderr(io.StringIO()) as stderr, patch(
            "maintain_mcp.server_installation", return_value=SimpleNamespace(
                version="1.0.0", package=Path(temporary),
            ),
        ), patch("maintain_mcp.resolve_release", side_effect=release), patch(
            "maintain_mcp.apply_server", side_effect=apply,
        ):
            root = Path(temporary)
            rows = maintain_software(entries, set(entries), root / ".mcp-list.json", root / "maintenance", 64, 4)
        self.assertEqual(rows[0]["error_message"], "REA release query failed")
        self.assertTrue(rows[1]["applied"])
        results = [event for event in map(json.loads, stderr.getvalue().splitlines())
                   if event["phase"] == "software_result"]
        self.assertEqual({row["name"]: row["status"] for row in results},
                         {"codegraph": "up_to_date", "rea": "error"})

    def test_pending_recovery_blocks_both_installations(self):
        entries = {"rea": {}, "codegraph": {}}
        with tempfile.TemporaryDirectory() as temporary, redirect_stderr(io.StringIO()), patch(
            "maintain_mcp.server_installation", return_value=SimpleNamespace(
                version="1.0.0", package=Path(temporary),
            ),
        ), patch("maintain_mcp.resolve_release", return_value=Release("2.0.0")), patch(
            "maintain_mcp.apply_server",
        ) as apply:
            root = Path(temporary)
            pending = root / "maintenance" / "needs-recovery"
            pending.mkdir(parents=True)
            operation = UpdateRun(pending)
            operation.state_is("recovery_required")
            original = operation.journal.read_bytes()
            rows = maintain_software(entries, set(entries), root / ".mcp-list.json", pending.parent, 64, 4)
            self.assertEqual(operation.journal.read_bytes(), original)
        apply.assert_not_called()
        for row in rows[:2]:
            self.assertEqual(row["status"], "error")
            self.assertIn(str(operation.journal), row["error_message"])

    def test_rea_upgrade_checks_installed_node_before_mutation(self):
        entries = {"rea": {}, "node": {}}
        row = result("rea", "update_available", "1.0.0", "2.0.0")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            owner = SimpleNamespace(package=root / "rea", version="1.0.0", start=("rea",), clients={})
            plan = Plan(rows={"rea": row}, releases={"rea": Release("2.0.0", node_engine="^24.0.0")},
                        servers={"rea": owner})
            target = root / "state"
            with patch("maintain_mcp.server_installation", return_value=owner), patch(
                "maintain_mcp.dependency_installation", return_value=("22.23.5", root / "node.exe"),
            ) as dependency, patch("maintain_mcp.run") as run:
                apply_server("rea", entries, plan, target, root)
            self.assertFalse(target.exists())
        dependency.assert_called_once_with("node", entries["node"], owner)
        run.assert_not_called()
        self.assertEqual(row["status"], "blocked")
        self.assertIn("installed Node is 22.23.5", row["error_message"])

    def test_progress_log_is_announced_and_removed_without_touching_journal(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stderr(io.StringIO()) as events:
            row = {}
            with new_run(Path(temporary), (row,)) as operation:
                operation.event("download_progress", bytes_downloaded=100)
                operation.state_is("committed")
                self.assertTrue(operation.log.is_file())
                self.assertIn('"bytes_downloaded": 100', operation.log.read_text(encoding="utf-8"))
            self.assertEqual(json.loads(events.getvalue().splitlines()[0]), {
                "phase": "progress_log_opened", "log_path": str(operation.log),
            })
            self.assertFalse(operation.log.exists())
            self.assertEqual(row, {"journal_path": str(operation.journal)})
            state = json.loads(operation.journal.read_text(encoding="utf-8"))
            self.assertEqual(state["state"], "committed")

    def test_failed_update_removes_temp_log_and_keeps_recovery_journal(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stderr(io.StringIO()):
            row = {}
            with self.assertRaisesRegex(MaintenanceError, "failed verification"):
                with new_run(Path(temporary), (row,)) as operation:
                    operation.state_is("recovery_required")
                    raise MaintenanceError("failed verification")
            self.assertFalse(operation.log.exists())
            state = json.loads(Path(row["journal_path"]).read_text(encoding="utf-8"))
            self.assertEqual(state["state"], "recovery_required")

    def test_locked_progress_log_is_reported_without_undoing_the_applied_state(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stderr(io.StringIO()) as events:
            row = {"applied": True}
            with ExitStack() as patches:
                with new_run(Path(temporary), (row,)) as operation:
                    patches.enter_context(patch.object(Path, "unlink", side_effect=PermissionError("locked")))
            self.assertTrue(operation.log.is_file())
            self.assertTrue(row["applied"])
            self.assertEqual(row["cleanup_pending"], [{"path": str(operation.log), "reason": "locked"}])
            self.assertIn("progress_cleanup_failed", events.getvalue())

    def test_adb_installs_while_ghidra_downloads_and_java_failure_is_isolated(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stderr(io.StringIO()):
            root = Path(temporary)
            adb_applied = threading.Event()
            names = ("ghidra", "jdk", "jadx", "adb")
            entries = {name: {} for name in names}
            releases = {
                name: Release("12.2", f"https://example.test/{name}.zip", f"{name}.zip",
                              "sha256", "0" * 64)
                for name in names
            }
            plan = Plan(rows={name: {"status": "update_available"} for name in names},
                        releases=releases, paths={name: root / name for name in names})
            applied = []

            def transfer(_curl, asset, directory, _connections, _emit, _stop):
                if asset.name == "ghidra":
                    self.assertTrue(adb_applied.wait(4))
                    raise OSError("digest mismatch")
                path = directory / asset.filename
                path.touch()
                return path

            def publish(_entries, state, _root, updates, _paths, _staged, _progress):
                names = set(updates)
                applied.append(names)
                self.assertEqual(names, {"adb"})
                state.rows["adb"].update(applied=True, status="up_to_date")
                adb_applied.set()
                return ()

            def stage(name, _entry, _release, current, _archive):
                return current, root / f"staged-{name}"

            with patch("mcp_transfer._download", side_effect=transfer), patch(
                "mcp_transfer.shutil.which", return_value="curl",
            ), patch("maintain_mcp.stage_dependency", side_effect=stage), patch(
                "maintain_mcp.apply_dependency_group", side_effect=publish,
            ):
                apply_dependencies(entries, plan, root / "runs", 64, 4)

            self.assertEqual(applied, [{"adb"}])
            self.assertTrue(plan.rows["adb"]["applied"])
            self.assertEqual(plan.rows["ghidra"]["status"], "error")
            self.assertEqual(plan.rows["jdk"]["status"], "blocked")
            self.assertEqual(plan.rows["jadx"]["status"], "blocked")
            self.assertEqual(list((root / "runs").glob("*/events.jsonl")), [])

    def test_matching_software_version_is_skipped(self):
        row = compare("adb", "37.0.3", Path("ADB"), Release("37.0.3"))
        self.assertEqual(row["status"], "up_to_date")

    @unittest.skipUnless(sys.platform == "win32", "IDM is a Windows downloader")
    def test_idm_archive_uses_configured_cache_and_is_removed_after_staging(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stderr(io.StringIO()):
            root = Path(temporary)
            cache = root / "cache"
            cache.mkdir()
            unrelated = cache / "other-download.zip"
            unrelated.write_bytes(b"keep")
            executable = root / "IDMan.exe"
            executable.touch()
            data = b"verified package"
            release = Release("1.2", "https://example.test/adb.zip", "adb.zip", "sha256",
                              hashlib.sha256(data).hexdigest(), len(data))
            row = {"status": "update_available"}
            plan = Plan(rows={"adb": row}, releases={"adb": release}, paths={"adb": root / "adb"})

            def submit(command, **_options):
                self.assertEqual(command[:5], [str(executable), "/n", "/d", release.url, "/p"])
                self.assertEqual(command[6:], ["/f", release.filename])
                task_dir = Path(command[5])
                self.assertEqual(task_dir.parent, cache)
                (task_dir / release.filename).write_bytes(data)
                return type("Submitted", (), {"poll": lambda self: 0})()

            def stage(name, _entry, _release, current, archive):
                self.assertEqual(archive.read_bytes(), data)
                return current, root / f"staged-{name}"

            def publish(*_args):
                row.update(status="up_to_date", applied=True)
                return ()

            with patch("mcp_transfer.subprocess.Popen", side_effect=submit), patch(
                "mcp_transfer.shutil.which", side_effect=AssertionError("unexpected curl lookup"),
            ), patch("maintain_mcp.stage_dependency", side_effect=stage), patch(
                "maintain_mcp.apply_dependency_group", side_effect=publish,
            ):
                apply_dependencies({"adb": {}}, plan, root / "runs", 64, 4,
                                   idm=IdmDownload(executable, cache))

            self.assertTrue(row["applied"])
            self.assertEqual(list(cache.iterdir()), [unrelated])
            self.assertEqual(unrelated.read_bytes(), b"keep")

    def test_same_jadx_filename_with_wrong_digest_needs_replacement(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "jadx-headless-mcp-0.8.0-all.jar"
            path.write_bytes(b"not the pinned JAR")
            release = Release("0.8.0", digest_algorithm="sha256", digest="0" * 64)
            self.assertEqual(compare("jadx", "0.8.0", path, release)["status"], "update_available")

    def test_toml_change_preserves_other_tables_and_native_client_fields(self):
        raw = (
            b'[mcp_servers.rea]\ncommand = "node.exe"\n'
            b'tool_timeout_sec = 120\n[mcp_servers.rea.env]\nJAVA_HOME = "old"\n'
            b'[mcp_servers.other]\n# untouched\ncommand = "other"\n'
        )
        client = Client("codex", Path("config.toml"), "mcp_servers.rea", raw, {})
        updated = client.with_settings({"env": {"JAVA_HOME": r"D:\jdk25"}})
        self.assertIn(b'JAVA_HOME = "D:\\\\jdk25"\n', updated)
        self.assertIn(b'tool_timeout_sec = 120\n', updated)
        self.assertEqual(updated.partition(b"[mcp_servers.other]")[2], raw.partition(b"[mcp_servers.other]")[2])

    def test_dependency_update_publishes_shared_client_config_once(self):
        for outcome in ("committed", "verification failed", "external edit"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                real = root / "workbuddy"
                real.mkdir()
                alias = root / "workbuddy-ai"
                if sys.platform == "win32":
                    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(real)],
                                   check=True, capture_output=True, timeout=10)
                else:
                    alias.symlink_to(real, target_is_directory=True)
                config = real / "mcp.json"
                alternate = alias / config.name
                raw = b'{"servers":{"rea":{"command":"old"},"second":{"command":"old"}},"unrelated":true}\n'
                config.write_bytes(raw)
                server = SimpleNamespace(clients=load_clients({"clients": {
                    "workbuddy-ai": {"path": str(alternate), "serverKey": "servers.rea"},
                    "workbuddy": {"path": str(config), "serverKey": "servers.rea"},
                    "second": {"path": str(alternate), "serverKey": "servers.second"},
                }}))
                target, staged = root / "new-node", root / "staged-node"
                staged.mkdir()
                (root / "run").mkdir()
                operation = UpdateRun(root / "run")
                external = raw.replace(b'"unrelated":true', b'"unrelated":false')

                def event(phase, **_fields):
                    if phase == "installed" and outcome == "external edit":
                        alternate.write_bytes(external)

                def verify():
                    live = json.loads(alternate.read_bytes())
                    self.assertEqual(live["servers"], {
                        name: {"command": str(target / "node.exe")} for name in ("rea", "second")
                    })
                    self.assertTrue(live["unrelated"])
                    if outcome == "verification failed":
                        raise MaintenanceError("verification failed")

                with ExitStack() as stack:
                    stack.enter_context(patch("mcp_install.verify_payload"))
                    stack.enter_context(patch.object(operation, "event", side_effect=event))
                    if outcome != "committed":
                        error = ("Client configuration changed during maintenance"
                                 if outcome == "external edit" else outcome)
                        stack.enter_context(self.assertRaisesRegex(MaintenanceError, error))
                    install_dependencies({}, {"node": Release("22.23.5")}, {"node": root / "old-node"},
                                         {}, server, operation, verify, prepared={"node": (target, staged)})

                state = json.loads(operation.journal.read_text())
                config_changes = [change for change in state["changes"] if "name" not in change]
                if outcome == "external edit":
                    self.assertEqual(config_changes, [])
                    self.assertEqual(config.read_bytes(), external)
                else:
                    (change,) = config_changes
                    self.assertEqual(Path(change["target"]), config)
                    self.assertEqual(Path(change["backup"]).read_bytes(), raw)
                if outcome == "committed":
                    self.assertEqual(state["state"], "committed")
                    self.assertTrue(target.is_dir())
                else:
                    self.assertEqual(state["state"], "rolled_back")
                    self.assertFalse(target.exists())
                    if outcome == "verification failed":
                        self.assertEqual(alternate.read_bytes(), raw)

    def test_failed_verification_restores_live_binary_group(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            live = root / "ADB"
            live.mkdir()
            (live / "old").write_bytes(b"original")
            archive = root / "candidate.zip"
            with ZipFile(archive, "w") as zipped:
                zipped.writestr("platform-tools/new", b"candidate")
            log = root / "run"
            log.mkdir()
            operation = UpdateRun(log)
            entries = {"adb": {"installation": {"root": str(live)}}}
            server = type("Server", (), {"clients": {}})()

            def fail():
                self.assertTrue((live / "new").is_file())
                raise MaintenanceError("MCP verification failed")

            with patch("mcp_install.verify_payload"), patch.object(operation, "event"):
                with self.assertRaisesRegex(MaintenanceError, "MCP verification failed"):
                    install_dependencies(entries, {"adb": Release("37.0.3")}, {"adb": live},
                                         {"adb": archive}, server, operation, fail)
            self.assertEqual((live / "old").read_bytes(), b"original")
            self.assertFalse((live / "new").exists())
            self.assertEqual(json.loads(operation.journal.read_text())["state"], "rolled_back")

    def test_successful_group_retains_the_exact_previous_installation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            live = root / "ADB"
            live.mkdir()
            (live / "old").write_bytes(b"original")
            archive = root / "candidate.zip"
            with ZipFile(archive, "w") as zipped:
                zipped.writestr("platform-tools/new", b"candidate")
            journal_root = root / "run"
            journal_root.mkdir()
            operation = UpdateRun(journal_root)
            entries = {"adb": {"installation": {"root": str(live)}}}
            server = type("Server", (), {"clients": {}})()

            def verify():
                self.assertEqual((live / "new").read_bytes(), b"candidate")

            with patch("mcp_install.verify_payload"), patch.object(operation, "event"):
                install_dependencies(entries, {"adb": Release("37.0.3")}, {"adb": live},
                                     {"adb": archive}, server, operation, verify)
            state = json.loads(operation.journal.read_text())
            self.assertEqual(state["state"], "committed")
            (retired,) = state["retired"]
            self.assertEqual(retired["role"], "rollback")
            self.assertEqual((Path(retired["path"]) / "old").read_bytes(), b"original")
            self.assertEqual((live / "new").read_bytes(), b"candidate")

    def test_locked_older_artifact_stays_pending_and_latest_rollback_is_protected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            files = []
            logs = root / "runs"
            logs.mkdir()
            for index, version in enumerate(("0.7.0", "0.7.1")):
                path = root / f"jadx-headless-mcp-{version}-all.jar"
                path.write_bytes(b"fixture")
                folder = logs / str(index)
                folder.mkdir()
                operation = UpdateRun(folder)
                operation.register_retired("jadx", path, "rollback")
                operation.state_is("committed")
                files.append(path)
            entries = {"jadx": {"installation": {"root": str(root)}}}
            with patch("mcp_install.recycle", side_effect=MaintenanceError("occupied")) as recycle:
                pending = cleanup(logs, entries, [], {"jadx"}, lambda *_a, **_kw: None)
            recycle.assert_called_once_with(files[0])
            self.assertEqual(pending, [{"name": "jadx", "path": str(files[0]), "reason": "occupied"}])
            self.assertTrue(all(path.is_file() for path in files))
