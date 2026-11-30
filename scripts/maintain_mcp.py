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
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from queue import Queue

from agent_skill_updater import AgentSkillUpdaterError, skill_update_lock
from mcp_install import (
    UpdateRun, cleanup, clear_staging, emit_event, install_dependencies, read_journals,
    registered_environment_paths, stage_dependency, verify_mcp, write_atomic,
)
from mcp_local import (
    MaintenanceError, NotInstalled, dependency_installation, is_link, lookup, read_config,
    read_json, run, server_installation,
)
from mcp_sources import Release, node_engine_accepts, resolve_release, version_key
from mcp_transfer import Asset, IdmDownload, stream_assets
from skills_registry import registry_update_lock
from stdio_utils import JsonArgumentParser, configure_windows_utf8_stdio

PRODUCTS = {
    "rea": "npm", "codegraph": "npm", "node": "nodejs", "ghidra": "github-releases",
    "jdk": "adoptium", "jadx": "rea-release-metadata", "adb": "android-sdk-repository",
    "apktool": "github-releases",
}
MCP_SERVERS = ("rea", "codegraph")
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
    download = data.get("download", {})
    if not isinstance(download, dict):
        raise MaintenanceError("download must be an object")
    jobs = download.get("concurrency", 64)
    concurrent_assets = download.get("concurrentAssets", 4)
    if type(concurrent_assets) is not int or not 1 <= concurrent_assets <= 4:
        raise MaintenanceError("download.concurrentAssets must be an integer between 1 and 4")
    if type(jobs) is not int or not 1 <= jobs <= 64:
        raise MaintenanceError("download.concurrency must be an integer between 1 and 64")
    idm = None
    if "idm" in download:
        options = download["idm"]
        if (not isinstance(options, dict) or options.keys() != {"executable", "cache"}
                or not all(isinstance(value, str) and Path(value).is_absolute() for value in options.values())):
            raise MaintenanceError("download.idm requires absolute executable and cache paths")
        idm = IdmDownload(Path(options["executable"]), Path(options["cache"]))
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
    return entries, jobs, concurrent_assets, idm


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
    if target in MCP_SERVERS:
        return {target}
    return selected & set(MCP_SERVERS) if target is None else selected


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


def build_plan(entries, scope, local_only):
    plan = Plan()
    requires_rea = bool(scope - {"codegraph"})
    for name in MCP_SERVERS:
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
    def probe(name, ghidra_target=None, ghidra_path=None):
        local = path = None
        try:
            if name in plan.servers:
                server = plan.servers[name]
                local, path = server.version, server.package
            else:
                local, path = dependency_installation(name, entries[name], rea)
            emit_event("checking_release", name=name, local_version=local)
            release = resolve_release(
                name, entries, local, rea_root=rea.package if rea else None,
                ghidra_release=ghidra_target, ghidra_root=ghidra_path,
                on_retry=lambda **fields: emit_event("release_retry", name=name, **fields),
            )
            return compare(name, local, path, release), path, release
        except NotInstalled as exc:
            return result(name, "not_installed", local, error=str(exc)), path, None
        except ERRORS as exc:
            return result(name, "error", local, error=str(exc)), path, None

    def record(name, observation):
        row, path, release = observation
        plan.rows[name] = row
        if path is not None:
            plan.paths[name] = path
        if release is not None:
            plan.releases[name] = release

    with ThreadPoolExecutor(max_workers=4) as probes:
        pending = {}
        for name in PRODUCTS:
            if name not in scope or name in plan.rows:
                continue
            if entries[name].get("updatePolicy") == "local-only" or (name != "codegraph" and local_only):
                plan.rows[name] = result(name, "local_only")
            elif name not in {"rea", "codegraph"} and rea is None:
                status = "error" if plan.rows.get("rea", {}).get("status") == "error" else "not_installed"
                plan.rows[name] = result(name, status, error="REA ownership was not verified")
            elif name != "jdk":
                pending[name] = probes.submit(probe, name)

        if "jdk" in scope and "jdk" not in plan.rows:
            if "ghidra" in pending:
                record("ghidra", pending.pop("ghidra").result())
            ghidra_status = plan.rows.get("ghidra", {}).get("status")
            if ghidra_status == "error":
                plan.rows["jdk"] = result("jdk", "error", error="Cannot select JDK while Ghidra release resolution is unresolved")
            else:
                target = plan.releases.get("ghidra") if ghidra_status == "update_available" else None
                pending["jdk"] = probes.submit(probe, "jdk", target, plan.paths.get("ghidra"))
        for name, task in pending.items():
            record(name, task.result())
    plan.rows = {name: plan.rows[name] for name in PRODUCTS if name in plan.rows}
    return plan


def mark_applied(row, installed, *, restart):
    row.update(status="up_to_date", local_version=installed, action="updated", applied=True,
               restart_required=restart)


@contextmanager
def new_run(root, rows, *, progress=None, publish_journal=True):
    path = root / f"{time.time_ns()}-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True)
    operation = UpdateRun(path)
    if publish_journal:
        for row in rows:
            row["journal_path"] = str(operation.journal)
    if progress is not None:
        operation.event = progress.event
        yield operation
        return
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


def apply_server(name, entries, plan, root, skills_root=None):
    row, release, before = plan.rows[name], plan.releases[name], plan.servers[name]
    expected = release.version
    current_owner = server_installation(name, entries[name])
    if (current_owner.package != before.package or current_owner.version != before.version
            or current_owner.start != before.start
            or {key: (client.path, client.settings) for key, client in current_owner.clients.items()}
            != {key: (client.path, client.settings) for key, client in before.clients.items()}):
        raise MaintenanceError(f"{name} installation or registration changed after the update check")
    before = current_owner
    if name == "rea" and not release.node_engine:
        raise MaintenanceError(f"REA {expected} did not publish a Node engine requirement")
    if name == "rea":
        node, _ = dependency_installation("node", entries["node"], before)
        if not node_engine_accepts(node, release.node_engine):
            row.update(status="blocked", error_message=(
                f"REA {expected} requires Node {release.node_engine}; installed Node is {node}"
            ))
            return
    if name == "codegraph":
        verify_codegraph_prefix(before)
    with new_run(root, (row,)) as operation:
        cache = os.environ.get("LOCALAPPDATA")
        npm_logs = set((Path(cache) / "npm-cache/_logs").glob("*-debug-0.log")) if cache else set()
        snapshots = codegraph_snapshots(before, operation) if name == "codegraph" else ()
        operation.event("installing", name=name, version=expected, log_path=str(operation.log))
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
            with registry_update_lock(skills_root, wait=120):
                applied = json.loads(run(current.command(*args, "--yes", "--json"),
                                         env=current.environment(), timeout=90))
            if applied.get("status") != "ready":
                raise MaintenanceError(f"REA Skill setup returned {applied.get('status')}")
        operation.event("verifying_mcp", name=name, version=expected)
        verify_mcp(current, current.version)
        record_displacements(name, before.package, output + "\n" + read_npm_log_update(npm_logs, before.package), operation)
        operation.state_is("committed")
        operation.event("verified", name=name, version=current.version)


def prepare_assets(updates):
    assets = []
    for name, release in updates.items():
        if not all((release.url, release.filename, release.digest_algorithm, release.digest)):
            raise MaintenanceError(f"Incomplete release identity for {name} {release.version}")
        assets.append(Asset(name, release.url, release.filename, release.digest_algorithm,
                            release.digest, release.size))
    return assets


JAVA_PROVIDERS = {"ghidra", "jdk", "jadx"}


def apply_dependency_group(entries, plan, root, updates, paths, prepared, progress):
    rows = tuple(plan.rows[name] for name in updates)
    check_active_journal(root)
    with new_run(root, rows, progress=progress) as operation:
        rea = server_installation("rea", entries["rea"])

        def verify():
            current = server_installation("rea", entries["rea"])
            verify_mcp(current, rea.version)
            for name, release in updates.items():
                actual, location = dependency_installation(name, entries[name], current)
                if version_key(actual) != version_key(release.version):
                    raise MaintenanceError(f"{name} reports {actual} after installing {release.version}")
                plan.rows[name]["install_path"] = str(location)

        payloads = install_dependencies(entries, updates, paths, {}, rea, operation, verify, prepared=prepared)
        for name, release in updates.items():
            mark_applied(plan.rows[name], release.version, restart=name != "adb")
            operation.event("verified", name=name, version=release.version)
        return payloads


def dependency_groups(names):
    java = names & JAVA_PROVIDERS
    if "jdk" in java and "apktool" in names:
        java.add("apktool")
    groups = [frozenset(java)] if java else []
    groups.extend(frozenset({name}) for name in sorted(names - java))
    return {name: group for group in groups for name in group}


def apply_dependencies(entries, plan, root, concurrency, concurrent_assets, *, idm=None):
    updates = {
        name: plan.releases[name] for name, row in plan.rows.items()
        if name not in {"rea", "codegraph"} and row["status"] == "update_available"
    }
    java_unresolved = any(plan.rows.get(name, {}).get("status") == "error" for name in JAVA_PROVIDERS)
    if plan.rows.get("jdk", {}).get("status") in {"error", "not_installed", "local_only"}:
        java_unresolved = java_unresolved or bool(updates.keys() & JAVA_PROVIDERS)
    for name in tuple(updates):
        if java_unresolved and name in JAVA_PROVIDERS:
            plan.rows[name].update(status="blocked", error_message="An authoritative Java dependency is unresolved")
            del updates[name]
    if not updates:
        return

    groups = dependency_groups(set(updates))
    prepared = {}
    ready = set()
    paths = dict(plan.paths)
    if "jdk" not in paths and set(updates) & (JAVA_PROVIDERS | {"apktool"}):
        try:
            _, paths["jdk"] = dependency_installation("jdk", entries["jdk"], plan.servers["rea"])
        except ERRORS as exc:
            for name in updates.keys() & (JAVA_PROVIDERS | {"apktool"}):
                plan.rows[name].update(status="blocked", error_message=str(exc))
            updates = {name: value for name, value in updates.items() if plan.rows[name]["status"] == "update_available"}
            if not updates:
                return
            groups = dependency_groups(set(updates))
    assets = prepare_assets(updates)
    # The download run owns the progress log. Each group owns its installation journal.
    with new_run(root, tuple(plan.rows[name] for name in updates), publish_journal=False) as progress:
        directory = idm.new_directory() if idm is not None else progress.path / "downloads"
        def stage(name, transfer):
            archive = transfer.result()
            payload = stage_dependency(name, entries[name], updates[name], paths[name], archive)
            archive.unlink()
            return payload

        completed = Queue()
        with ThreadPoolExecutor(max_workers=concurrent_assets) as staging, stream_assets(
            assets, directory, concurrency, concurrent_assets, progress.event, idm=idm,
        ) as downloads:
            def stage_finished_download(transfer):
                name = downloads[transfer]
                task = staging.submit(stage, name, transfer)
                task.add_done_callback(lambda finished: completed.put((name, finished)))

            for transfer in downloads:
                transfer.add_done_callback(stage_finished_download)

            for _ in downloads:
                name, task = completed.get()
                try:
                    prepared[name] = task.result()
                except ERRORS as exc:
                    plan.rows[name].update(status="error", error_message=str(exc))
                    progress.event("package_failed", name=name, error_message=str(exc))
                else:
                    progress.event("staged", name=name, version=updates[name].version)
                ready.add(name)
                group = groups[name]
                if not group <= ready:
                    continue
                failed = group - prepared.keys()
                if failed:
                    for member in group - failed:
                        plan.rows[member].update(status="blocked", error_message=f"Installation requires {', '.join(sorted(failed))}")
                    continue
                candidates = {member: updates[member] for member in updates if member in group}
                try:
                    payloads = apply_dependency_group(entries, plan, root, candidates, paths, prepared, progress)
                except ERRORS as exc:
                    for member in group:
                        plan.rows[member].update(status="error", error_message=str(exc))
                    continue
                try:
                    clear_staging(payloads)
                except OSError as exc:
                    for member in group:
                        plan.rows[member].setdefault("cleanup_pending", []).append({
                            "path": str(prepared[member][1].parent), "reason": str(exc),
                        })
        if (idm is None or prepared.keys() == updates.keys()) and not any(directory.iterdir()):
            directory.rmdir()
        progress.journal.unlink()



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


def rea_policy(entries, registry):
    return entries.get("rea", {}).get("updatePolicy") == "local-only" or rea_local_only(registry)


@contextmanager
def software_transaction(root):
    # The registered servers can share both the global npm prefix and client configuration files.
    with skill_update_lock(root, wait=2100):
        check_active_journal(root)
        yield


def maintain_server(name, entries, registry, root):
    started = time.monotonic()
    emit_event("checking", name=name)
    row = result(name, "error")
    try:
        plan = build_plan(entries, {name}, name == "rea" and rea_policy(entries, registry))
        row = plan.rows[name]
        if root is not None:
            row.update(action="none", applied=False)
        if root is not None and row["status"] == "update_available":
            emit_event("waiting_for_install_lock", name=name, version=row["remote_version"])
            with software_transaction(root):
                if name == "rea" and rea_policy(entries, registry):
                    row = result(name, "local_only", action="none", applied=False)
                else:
                    apply_server(name, entries, plan, root, registry.parent)
        elif name == "rea" and row["status"] == "up_to_date":
            emit_event("verifying_mcp", name=name, version=row["local_version"])
            verify_mcp(plan.servers[name], row["local_version"])
    except ERRORS as exc:
        row.update(status="error", error_message=str(exc))
    emit_event("software_result", **row, elapsed_seconds=round(time.monotonic() - started, 2))
    return row


def maintain_software(entries, scope, registry, root, concurrency, concurrent_assets, *, idm=None):
    if root is not None and os.path.lexists(root) and (is_link(root) or not root.is_dir()):
        raise MaintenanceError(f"Unsafe software maintenance directory: {root}")
    names = [name for name in MCP_SERVERS if name in scope]
    if names:
        with ThreadPoolExecutor(max_workers=len(names)) as workers:
            tasks = [workers.submit(maintain_server, name, entries, registry, root) for name in names]
            completed = {}
            for task in as_completed(tasks):
                row = task.result()
                completed[row["name"]] = row
        rows = {name: completed[name] for name in names}
    elif scope:
        with software_transaction(root) if root is not None else nullcontext():
            plan = build_plan(entries, scope, rea_policy(entries, registry))
            rows = plan.rows
            if root is not None:
                for row in rows.values():
                    row.update(action="none", applied=False)
                try:
                    apply_dependencies(entries, plan, root, concurrency, concurrent_assets, idm=idm)
                except ERRORS as exc:
                    for row in rows.values():
                        if row["status"] == "update_available":
                            row.update(status="error", error_message=str(exc))
    else:
        rows = {}
    if root is not None and root.exists() and scope:
        try:
            with software_transaction(root):
                eligible = {name for name in rows if rows[name]["status"] not in {"local_only", "error"}}
                if any(item["name"] in eligible for _, data in read_journals(root) for item in data["retired"]):
                    def report_cleanup(phase, **fields):
                        emit_event(phase, **fields)
                        if phase == "recycled":
                            rows[fields["name"]].setdefault("recycled", []).append(fields["path"])

                    for item in cleanup(root, entries, registration_paths(entries), eligible, report_cleanup):
                        rows[item["name"]].setdefault("cleanup_pending", []).append(item)
        except ERRORS as exc:
            rows["__cleanup__"] = result("__cleanup__", "error", error=str(exc), applied=False)
    return list(rows.values())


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
            entries, concurrency, concurrent_assets, idm = read_registry(args.registry)
            scope = dependency_scope(entries, args.entry)
            root = None
            if args.operation == "update":
                if os.name != "nt":
                    raise MaintenanceError("Software installation is currently supported on Windows")
                root = args.registry.parent.parent / "mcp-maintenance"
            rows = maintain_software(entries, scope, args.registry, root, concurrency, concurrent_assets, idm=idm)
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
