#!/usr/bin/env python3
"""Check and maintain installed software registered in .mcp-list.json."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from agent_skill_updater import AgentSkillUpdaterError, skill_update_lock
from mcp_install import (
    UpdateRun, cleanup, clear_staging, install_dependencies, read_journals,
    registered_environment_paths, verify_mcp, write_atomic,
)
from mcp_local import (
    MaintenanceError, NotInstalled, dependency_installation, is_link, lookup, read_config,
    read_json, run, server_installation,
)
from mcp_sources import Release, node_engine_accepts, resolve_release, version_key
from mcp_transfer import Asset, download_assets
from stdio_utils import JsonArgumentParser, configure_windows_utf8_stdio

PRODUCTS = {
    "rea": "npm", "codegraph": "npm", "node": "nodejs", "ghidra": "github-releases",
    "jdk": "adoptium", "jadx": "rea-release-metadata", "adb": "android-sdk-repository",
    "apktool": "github-releases",
}
ERRORS = (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, AgentSkillUpdaterError)
NPM_REGISTRY = "https://registry.npmjs.org/"


def result(name, status, local=None, remote=None, error=None, **values):
    return {
        "name": name, "status": status, "local_version": local, "remote_version": remote,
        "error_message": error, **values,
    }


def read_registry(path):
    if is_link(path):
        raise MaintenanceError(f"Software registry must be a regular file: {path}")
    data = read_json(path)
    if (not isinstance(data, dict) or type(data.get("version")) is not int
            or data["version"] != 1 or not isinstance(data.get("entries"), dict)):
        raise MaintenanceError(f"Invalid version 1 registry: {path}")
    entries = data["entries"]
    jobs = data.get("download", {}).get("concurrency", 64)
    if type(jobs) is not int or not 1 <= jobs <= 64:
        raise MaintenanceError("download.concurrency must be an integer between 1 and 64")
    for name, entry in entries.items():
        if (name not in PRODUCTS or entry.get("kind") != ("mcp" if name in {"rea", "codegraph"} else "dependency")
                or entry["source"]["type"] != PRODUCTS[name]):
            raise MaintenanceError(f"Unsupported software entry: {name}")
        if "fallback" in entry["source"] or {"checkCommand", "updateCommand"} & entry["installation"].keys():
            raise MaintenanceError(f"Remove alternate download sources and shell commands from {name}")
        dependencies = entry.get("dependencies", [])
        if (not isinstance(dependencies, list) or len(set(dependencies)) != len(dependencies)
                or not set(dependencies) <= entries.keys()):
            raise MaintenanceError(f"Invalid dependency references in {name}")
    return entries, jobs


def dependency_scope(entries, target):
    if target is not None and target not in entries:
        raise MaintenanceError(f"Entry is absent from .mcp-list.json: {target}")
    selected = set()

    def visit(name, ancestors):
        if name in ancestors:
            raise MaintenanceError(f"Dependency cycle at {name}")
        if name in selected:
            return
        for dependency in entries[name].get("dependencies", []):
            visit(dependency, ancestors | {name})
        selected.add(name)

    for name in entries if target is None else (target,):
        visit(name, set())
    return selected


def rea_local_only(registry):
    policy = registry.parent / "reverse-engineer-anything" / ".openskills.json"
    if not os.path.lexists(policy):
        return False
    if is_link(policy) or not policy.is_file():
        raise MaintenanceError(f"Unsafe REA Skill metadata: {policy}")
    return read_json(policy).get("updatePolicy") == "local-only"


def compare(name, version, path, release):
    installed, target = version_key(version), version_key(release.version)
    if name == "jadx":
        if path.is_file() and release.digest:
            with path.open("rb") as stream:
                identical = hashlib.file_digest(stream, release.digest_algorithm).hexdigest() == release.digest
        else:
            identical = False
        status = "up_to_date" if installed == target and identical else "update_available"
    else:
        status = "update_available" if installed < target else "up_to_date"
    return result(name, status, version, release.version, install_path=str(path))


@dataclass
class Plan:
    rows: dict = field(default_factory=dict)
    releases: dict[str, Release] = field(default_factory=dict)
    paths: dict[str, Path] = field(default_factory=dict)
    servers: dict = field(default_factory=dict)

    def observe(self, name, installed, path, release):
        self.releases[name] = release
        self.paths[name] = path
        self.rows[name] = compare(name, installed, path, release)


def build_plan(entries, scope, local_only):
    plan = Plan()
    requires_rea = bool(scope - {"codegraph"})
    for name in ("rea", "codegraph"):
        if ((name == "rea" and (not requires_rea or local_only))
                or (name == "codegraph" and name not in scope)
                or entries.get(name, {}).get("updatePolicy") == "local-only"):

            continue
        error = None
        try:
            plan.servers[name] = server_installation(name, entries[name])
        except NotInstalled as exc:
            error = result(name, "not_installed", error=str(exc))
        except ERRORS as exc:
            error = result(name, "error", error=str(exc))
        if error and name in scope:
            plan.rows[name] = error
    rea = plan.servers.get("rea")
    if rea is not None and "jdk" in scope and "ghidra" not in scope:
        try:
            _, plan.paths["ghidra"] = dependency_installation("ghidra", entries["ghidra"], rea)
        except ERRORS as exc:
            plan.rows["jdk"] = result("jdk", "error", error=f"Cannot read Ghidra Java requirements: {exc}")
    for name in PRODUCTS:
        if name not in scope or name in plan.rows:
            continue
        if entries[name].get("updatePolicy") == "local-only" or (name != "codegraph" and local_only):
            plan.rows[name] = result(name, "local_only")
            continue
        if name not in {"rea", "codegraph"} and rea is None:
            status = "error" if plan.rows.get("rea", {}).get("status") == "error" else "not_installed"
            plan.rows[name] = result(name, status, error="REA ownership was not verified")
            continue
        local = path = None
        try:
            if name in plan.servers:
                server = plan.servers[name]
                local, path = server.version, server.package
            else:
                local, path = dependency_installation(name, entries[name], rea)
                plan.paths[name] = path
            ghidra_target = plan.releases.get("ghidra") if (
                plan.rows.get("ghidra", {}).get("status") == "update_available"
            ) else None
            if name == "jdk" and plan.rows.get("ghidra", {}).get("status") == "error":
                raise MaintenanceError("Cannot select JDK while Ghidra release resolution is unresolved")
            release = resolve_release(
                name, entries, local, rea_root=rea.package if rea else None,
                ghidra_release=ghidra_target, ghidra_root=plan.paths.get("ghidra"),
            )
            plan.observe(name, local, path, release)
        except NotInstalled as exc:
            plan.rows[name] = result(name, "not_installed", local, error=str(exc))
        except ERRORS as exc:
            plan.rows[name] = result(name, "error", local, error=str(exc))
    return plan


def mark_applied(row, installed, *, restart):
    row.update(status="up_to_date", local_version=installed, action="updated", applied=True,
               restart_required=restart)


@contextmanager
def new_run(root, rows):
    path = root / f"{time.time_ns()}-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True)
    operation = UpdateRun(path)
    for row in rows:
        row["journal_path"] = str(operation.journal)
    try:
        operation.event("progress_log_opened", log_path=str(operation.log))
        yield operation
    finally:
        try:
            operation.log.unlink(missing_ok=True)
        except OSError as exc:
            pending = {"path": str(operation.log), "reason": str(exc)}
            for row in rows:
                row.setdefault("cleanup_pending", []).append(pending)
            print(json.dumps({"phase": "progress_cleanup_failed", **pending}), file=sys.stderr, flush=True)


def check_active_journal(root):
    for journal, data in read_journals(root):
        if data["state"] in {"applying", "recovery_required"}:
            raise MaintenanceError(f"Software update requires recovery: {journal}")


def record_displacements(name, package, output, operation):
    pattern = r"(?i)(?P<path>[a-z]:\\[^'\r\n]*?\\\." + re.escape(package.name) + r"-[\w-]+)"
    candidates = {Path(match.group("path")) for match in re.finditer(pattern, output.replace("\\\\", "\\"))}
    for path in sorted(candidates):
        if path.parent != package.parent or not path.exists() or is_link(path):
            continue
        operation.register_retired(name, path, "npm", package_path=str(package))


def read_npm_log_update(before, package):
    log_root_value = os.environ.get("LOCALAPPDATA")
    if not log_root_value:
        return ""
    root = Path(log_root_value) / "npm-cache/_logs"
    logs = []
    for path in root.glob("*-debug-0.log"):
        if path in before:
            continue
        content = path.read_text(encoding="utf-8", errors="replace")
        if str(package).replace("\\", "\\\\") in content:
            logs.append(content.replace("\\\\", "\\"))
    return "\n".join(logs)


def verify_codegraph_prefix(server):
    npm_root = Path(run(["npm.cmd", "root", "-g"]).strip()).resolve(strict=True)
    if server.package != (npm_root / "@colbymchenry/codegraph").resolve(strict=True):
        raise MaintenanceError("Active npm prefix does not own the CodeGraph registration")


def codegraph_snapshots(server, operation):
    backups = operation.path / "config"
    backups.mkdir()
    snapshots = []
    for client in server.clients.values():
        snapshots.append((client.path, client.raw, client.key))
        if client.name == "codex":
            instructions = client.path.with_name("AGENTS.md")
            if instructions.is_file():
                raw = instructions.read_bytes()
                outside_codegraph_block(raw, instructions)
                snapshots.append((instructions, raw, None))
    for index, (path, content, _) in enumerate(snapshots):
        backup = backups / f"{index}-{path.name}"
        write_atomic(backup, content)
        operation.state["changes"].append({"target": str(path), "backup": str(backup)})
    operation.save()
    return snapshots


def outside_codegraph_block(content, path):
    start = b"<!-- CODEGRAPH_START -->"
    end = b"<!-- CODEGRAPH_END -->"
    if content.count(start) != 1 or content.count(end) != 1 or content.index(start) >= content.index(end):
        raise MaintenanceError(f"Expected one CodeGraph block in {path}")
    return content.partition(start)[0], content.partition(end)[2]


def verify_codegraph_refresh(snapshots):
    for path, before, key in snapshots:
        after = path.read_bytes()
        if after == before:
            continue
        if key is None:
            if outside_codegraph_block(before, path) != outside_codegraph_block(after, path):
                raise MaintenanceError(f"CodeGraph refresh changed text outside its block: {path}")
            continue
        original, refreshed = read_config(before, path), read_config(after, path)
        scope, name = key.rsplit(".", 1)
        original_scope, refreshed_scope = lookup(original, scope), lookup(refreshed, scope)
        original_settings, refreshed_settings = original_scope.pop(name), refreshed_scope.pop(name)
        if original != refreshed:
            raise MaintenanceError(f"CodeGraph refresh changed unrelated settings: {path}")
        if original_settings != refreshed_settings:
            if path.read_bytes() != after:
                raise MaintenanceError(f"CodeGraph configuration changed concurrently: {path}")
            write_atomic(path, before)


def apply_server(name, entries, plan, root):
    row, release, before = plan.rows[name], plan.releases[name], plan.servers[name]
    expected = release.version
    current_owner = server_installation(name, entries[name])
    if (current_owner.package != before.package or current_owner.version != before.version
            or current_owner.start != before.start
            or any(client.path.read_bytes() != client.raw for client in before.clients.values())):
        raise MaintenanceError(f"{name} installation or registration changed after the update check")
    if name == "rea" and not release.node_engine:
        raise MaintenanceError(f"REA {expected} did not publish a Node engine requirement")
    if name == "rea":
        node = plan.rows.get("node", {}).get("local_version")
        if not node or not node_engine_accepts(node, release.node_engine):
            raise MaintenanceError(f"REA {expected} requires Node {release.node_engine}")
    if name == "codegraph":
        verify_codegraph_prefix(before)
    with new_run(root, (row,)) as operation:
        cache = os.environ.get("LOCALAPPDATA")
        npm_logs = set((Path(cache) / "npm-cache/_logs").glob("*-debug-0.log")) if cache else set()
        snapshots = codegraph_snapshots(before, operation) if name == "codegraph" else ()
        operation.event("installing", name=name, version=expected)
        operation.state_is("applying")
        env = before.environment({"npm_config_registry": NPM_REGISTRY})
        if name == "rea":
            output = run(before.command("update", "--json"), env=env, timeout=1800)
            payload = json.loads(output)
            if payload.get("status") != "updated":
                raise MaintenanceError(f"Unexpected REA update result: {payload.get('status')}")
        else:
            output = run(before.command("upgrade", expected), env=env, timeout=1800)
            verify_codegraph_refresh(snapshots)
        current = server_installation(name, entries[name])
        if current.version != expected:
            raise MaintenanceError(f"{name} installed {current.version}, planned {expected}")
        mark_applied(row, current.version, restart=True)
        if name == "rea":
            args = ["setup", "--skill-client", "shared"]
            if "workbuddy" in current.clients:
                args += ["--skill-client", "workbuddy"]
            preview = json.loads(run(current.command(*args, "--dry-run", "--json"),
                                     env=current.environment(), timeout=90))
            if preview.get("status") not in {"planned", "ready"}:
                raise MaintenanceError(f"REA Skill setup preview returned {preview.get('status')}")
            applied = json.loads(run(current.command(*args, "--yes", "--json"),
                                     env=current.environment(), timeout=90))
            if applied.get("status") != "ready":
                raise MaintenanceError(f"REA Skill setup returned {applied.get('status')}")
        verify_mcp(current, current.version)
        record_displacements(name, before.package, output + "\n" + read_npm_log_update(npm_logs, before.package), operation)
        operation.state_is("committed")
        operation.event("verified", name=name, version=current.version)
        return current


def prepare_assets(updates):
    assets = []
    for name, release in updates.items():
        if not all((release.url, release.filename, release.digest_algorithm, release.digest)):
            raise MaintenanceError(f"Incomplete release identity for {name} {release.version}")
        assets.append(Asset(name, release.url, release.filename, release.digest_algorithm,
                            release.digest, release.size))
    return assets


def apply_dependencies(entries, plan, root, concurrency):
    updates = {
        name: plan.releases[name] for name, row in plan.rows.items()
        if name not in {"rea", "codegraph"} and row["status"] == "update_available"
    }
    if not updates:
        return
    with new_run(root, tuple(plan.rows[name] for name in updates)) as operation:
        directory = operation.path / "downloads"
        directory.mkdir()
        assets = prepare_assets(updates)
        files = download_assets(assets, directory, concurrency, operation.event)
        paths = dict(plan.paths)
        rea = plan.servers["rea"]
        if "jdk" not in paths and set(updates) & {"ghidra", "jadx", "apktool"}:
            _, paths["jdk"] = dependency_installation("jdk", entries["jdk"], rea)

        def verify():
            current = server_installation("rea", entries["rea"])
            verify_mcp(current, rea.version)
            for name, release in updates.items():
                actual, location = dependency_installation(name, entries[name], current)
                if version_key(actual) != version_key(release.version):
                    raise MaintenanceError(f"{name} reports {actual} after installing {release.version}")
                plan.rows[name]["install_path"] = str(location)

        payloads = install_dependencies(entries, updates, paths, files, rea, operation, verify)
        for name, release in updates.items():
            mark_applied(plan.rows[name], release.version, restart=name != "adb")
            operation.event("verified", name=name, version=release.version)
        try:
            clear_staging(payloads)
            for path in files.values():
                path.unlink()
            directory.rmdir()
        except OSError as exc:
            for row in (plan.rows[name] for name in updates):
                row["cleanup_pending"] = [{"path": str(operation.path), "reason": str(exc)}]
            operation.event("cleanup_pending", path=str(operation.path))


def registration_paths(entries):
    paths = registered_environment_paths(entries)
    for name in ("rea", "codegraph"):
        if name not in entries:
            continue
        try:
            active = server_installation(name, entries[name])
        except NotInstalled:
            continue
        paths.extend((active.launcher, active.package, *(Path(part) for part in active.start if Path(part).is_absolute())))
        for client in active.clients.values():
            values = [client.settings["command"], *client.settings.get("args", []),
                      *client.settings.get("env", {}).values()]
            paths.extend(Path(value).resolve() for value in values if isinstance(value, str) and Path(value).is_absolute())
    return paths


def update(entries, scope, local_only, root, concurrency):
    if os.path.lexists(root) and (is_link(root) or not root.is_dir()):
        raise MaintenanceError(f"Unsafe software maintenance directory: {root}")
    with skill_update_lock(root):
        check_active_journal(root)
        plan = build_plan(entries, scope, local_only)
        for row in plan.rows.values():
            row.update(action="none", applied=False)
        dependency_names = scope - {"rea", "codegraph"}
        dependency_errors = any(plan.rows[name]["status"] == "error" for name in dependency_names)
        rea_error = plan.rows.get("rea", {}).get("status") == "error"
        if plan.rows.get("rea", {}).get("status") == "update_available" and dependency_errors:
            plan.rows["rea"].update(status="blocked", error_message="Resolve REA dependency group errors first")
        if plan.rows.get("rea", {}).get("status") == "update_available":
            try:
                current = apply_server("rea", entries, plan, root)
                plan.servers["rea"] = current
                dependency_names = scope - {"rea", "codegraph"}
                refreshed = build_plan(entries, dependency_names, local_only)
                for name, row in refreshed.rows.items():
                    plan.rows[name] = {**row, "action": "none", "applied": False}
                plan.releases.update(refreshed.releases)
                plan.paths.update(refreshed.paths)
            except ERRORS as exc:
                plan.rows["rea"].update(status="error", error_message=str(exc))
                rea_error = True
        dependency_errors = any(plan.rows[name]["status"] == "error" for name in dependency_names)
        if not (rea_error or dependency_errors):
            try:
                apply_dependencies(entries, plan, root, concurrency)
            except ERRORS as exc:
                for name in dependency_names:
                    if plan.rows[name]["status"] == "update_available":
                        plan.rows[name].update(status="error", error_message=str(exc))
        else:
            for name in dependency_names:
                if plan.rows[name]["status"] == "update_available":
                    plan.rows[name].update(status="blocked", error_message="Resolve REA dependency group errors first")
        if plan.rows.get("codegraph", {}).get("status") == "update_available":
            try:
                check_active_journal(root)
                apply_server("codegraph", entries, plan, root)
            except ERRORS as exc:
                plan.rows["codegraph"].update(status="error", error_message=str(exc))
        if root.exists():
            try:
                check_active_journal(root)
                if any(data["retired"] for _, data in read_journals(root)):
                    def report_cleanup(phase, **fields):
                        print(json.dumps({"phase": phase, **fields}), file=sys.stderr, flush=True)
                        if phase == "recycled":
                            plan.rows[fields["name"]].setdefault("recycled", []).append(fields["path"])

                    pending = cleanup(
                        root, entries, registration_paths(entries),
                        {name for name in scope if plan.rows[name]["status"] not in {"local_only", "error"}},
                        report_cleanup,
                    )
                    for item in pending:
                        plan.rows[item["name"]].setdefault("cleanup_pending", []).append(item)
            except ERRORS as exc:
                plan.rows["__cleanup__"] = result("__cleanup__", "error", error=str(exc), applied=False)
        return list(plan.rows.values())


def cli(argv=None):
    configure_windows_utf8_stdio()
    parser = JsonArgumentParser(
        description="Maintain software configured in ~/.agents/skills/.mcp-list.json",
        json_error_factory=lambda message: [result("__arguments__", "error", error=message)],
    )
    parser.add_argument("operation", choices=("check", "update"))
    parser.add_argument("--entry", choices=tuple(PRODUCTS))
    parser.add_argument("--registry", type=Path, default=Path.home() / ".agents/skills/.mcp-list.json")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if not os.path.lexists(args.registry):
            rows = [result("__registry__", "skipped", reason="registry_missing", path=str(args.registry))]
        else:
            entries, concurrency = read_registry(args.registry)
            scope = dependency_scope(entries, args.entry)
            local_only = bool(scope - {"codegraph"}) and (
                entries.get("rea", {}).get("updatePolicy") == "local-only"
                or rea_local_only(args.registry)
            )
            if args.operation == "check":
                rows = list(build_plan(entries, scope, local_only).rows.values())
            else:
                if os.name != "nt":
                    raise MaintenanceError("Software installation is currently supported on Windows")
                root = args.registry.parent.parent / "mcp-maintenance"
                rows = update(entries, scope, local_only, root, concurrency)
    except ERRORS as exc:
        rows = [result("__maintenance__", "error", error=str(exc))]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            versions = f"{row['local_version'] or '-'} -> {row['remote_version'] or '-'}"
            print(f"{row['name']}: {row['status']} ({versions})", flush=True)
            if row["error_message"]:
                print(f"  {row['error_message']}")
    failed = {"error", "blocked"}
    return int(any(row["status"] in failed or row.get("cleanup_pending") for row in rows))


if __name__ == "__main__":
    sys.exit(cli())
