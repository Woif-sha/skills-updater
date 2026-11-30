"""Stage, verify, and publish updates to the client and its portable programs."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import sys
import threading
from pathlib import Path
from queue import Empty, Queue

from mcp_local import MaintenanceError, client_config_edits, is_link, locate, properties, read_json, run, version_in
from mcp_transfer import extract_zip


_stderr_lock = threading.Lock()


def emit_event(phase, **fields):
    _write_event(json.dumps({"phase": phase, **fields}, ensure_ascii=False, default=str))


def _write_event(line):
    with _stderr_lock:
        print(line, file=sys.stderr, flush=True)


def write_atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except OSError:
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class UpdateRun:
    def __init__(self, path):
        self.path = path
        self.log = path / "events.jsonl"
        self._event_lock = threading.Lock()
        self.journal = path / "journal.json"
        self.state = {"state": "preparing", "changes": [], "retired": []}
        self.save()

    def save(self):
        write_atomic(self.journal, json.dumps(self.state, indent=2).encode("utf-8"))

    def event(self, phase, **fields):
        line = json.dumps({"phase": phase, **fields}, ensure_ascii=False, default=str)
        with self._event_lock:
            with self.log.open("a", encoding="utf-8") as stream:
                stream.write(line + "\n")
            if phase != "download_progress" or os.environ.get("SKILLS_UPDATER_COORDINATED") == "1":
                _write_event(line)

    def state_is(self, state):
        self.state["state"] = state
        self.save()

    def register_retired(self, name, path, role, **details):
        if not path.exists() or is_link(path):
            return
        identity = path.stat()
        self.state["retired"].append({
            "name": name,
            "path": str(path.resolve(strict=True)),
            "role": role,
            "volume": identity.st_dev,
            "inode": identity.st_ino,
            **details,
        })
        self.save()


def copy_stage(source, target):
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    if parent.resolve() != parent.absolute() or is_link(parent):
        raise MaintenanceError(f"Unsafe installation parent: {parent}")
    workspace = Path(tempfile.mkdtemp(prefix=".mcp-stage-", dir=parent))
    if target.suffix.lower() == ".jar":
        payload = workspace / target.name
        shutil.copyfile(source, payload)
    else:
        unpacked = workspace / "unpacked"
        extract_zip(source, unpacked)
        items = list(unpacked.iterdir())
        if len(items) != 1 or not items[0].is_dir():
            raise MaintenanceError(f"Expected one top-level directory in {source.name}: {workspace}")
        payload = items[0]
    return payload


def destination(name, item, installation, discovered):
    version = item.version
    if not re.fullmatch(r"\d+(?:\.\d+){1,3}(?:\+\d+)?", version):
        raise MaintenanceError(f"Unsafe installation version: {version}")
    if name == "node":
        return Path(installation["root"]) / f"v{version}"
    if name == "ghidra":
        return Path(installation["root"]) / installation["directoryPattern"].format(version=version)
    if name == "jdk":
        return Path(installation["rootPattern"].format(major=version.split(".")[0])) / f"jdk-{version}"
    if name == "jadx":
        return Path(installation["root"]) / f"jadx-headless-mcp-{version}-all.jar"
    if name in {"adb", "apktool"}:
        return discovered
    raise MaintenanceError(f"Unsupported installation: {name}")


def verify_payload(name, staged, version, java):
    if name == "ghidra":
        metadata = properties((staged / "Ghidra/application.properties").read_text(encoding="utf-8"))
        actual = metadata.get("application.version")
        if not (staged / "support/analyzeHeadless.bat").is_file():
            raise MaintenanceError(f"Missing Ghidra headless launcher: {staged}")
    elif name == "node":
        actual = version_in(run([staged / "node.exe", "--version"]), r"^v([\d.]+)$", name)
    elif name == "jdk":
        home = staged / "bin"
        run([home / "javac.exe", "--version"])
        metadata = properties((staged / "release").read_text(encoding="utf-8"))
        actual = metadata["JAVA_RUNTIME_VERSION"].removesuffix("-LTS")
    elif name == "adb":
        metadata = properties((staged / "source.properties").read_text(encoding="utf-8"))
        actual = metadata["Pkg.Revision"]
        run([staged / "adb.exe", "version"])
    elif name == "apktool":
        actual = version_in(
            run([java / "bin/java.exe", "-jar", staged, "--version"]),
            r"^([\d.]+)\s*$", name,
        )
    elif name == "jadx":
        from zipfile import ZipFile
        with ZipFile(staged) as archive:
            if "jadx/api/JadxDecompiler.class" not in archive.namelist():
                raise MaintenanceError(f"JADX API missing from {staged}")
        actual = version
    else:
        raise MaintenanceError(f"Unknown payload verifier: {name}")
    if actual != version:
        raise MaintenanceError(f"{name} version mismatch: expected {version}, found {actual}")


def config_overrides(staged, entries):
    return {
        entries[name]["installation"]["environment"]: str(path)
        for name, path in staged.items() if name in {"ghidra", "jdk", "jadx"}
    }


def doctor(server, env, executable, providers):
    command = [str(executable), *server.start[1:], "doctor"]
    for provider in providers:
        command.extend(("--provider", provider))
    command.append("--json")
    result = json.loads(run(command, env=server.environment(env), timeout=90))
    if result.get("healthy") is not True:
        raise MaintenanceError("REA provider doctor did not verify the selected installation")


def mcp_version(command, env, *, timeout=35):
    message = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                   "clientInfo": {"name": "skills-updater", "version": "1"}},
    }
    process = subprocess.Popen(
        [str(part) for part in command], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, encoding="utf-8",
    )
    replies = Queue()

    def read():
        for line in process.stdout:
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if parsed.get("id") == 1:
                replies.put(parsed)
                return
        replies.put({})

    try:
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()
        threading.Thread(target=read, daemon=True).start()
        try:
            reply = replies.get(timeout=timeout)
        except Empty as exc:
            raise MaintenanceError("MCP initialize timed out") from exc
        identity = reply.get("result", {}).get("serverInfo", {})
        if not identity.get("version"):
            raise MaintenanceError(f"MCP returned no version: {reply.get('error', 'closed')}")
        return identity["version"]
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=4)
        process.stdout.close()


def verify_mcp(server, expected):
    for client in server.clients.values():
        config = client.settings
        try:
            actual = mcp_version(
                [locate(config["command"]), *config.get("args", [])],
                {**os.environ, **config.get("env", {})},
            )
        except MaintenanceError as exc:
            raise MaintenanceError(f"{client.name}: {exc}") from exc
        if actual != expected:
            raise MaintenanceError(f"{client.name} MCP reports {actual}, expected {expected}")


def user_environment_value(name):
    if os.name != "nt":
        return None
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            return winreg.QueryValueEx(key, name)
    except FileNotFoundError:
        return None


def owned_user_environment(settings, entries, paths):
    changes = []
    for name in ("ghidra", "jdk", "jadx"):
        if name not in paths or name not in entries:
            continue
        variable = entries[name]["installation"]["environment"]
        if variable not in settings:
            continue
        current = user_environment_value(variable)
        if current is None:
            continue
        value, value_type = current
        if not isinstance(value, str) or Path(value).resolve() != paths[name]:
            continue
        changes.append((variable, value, settings[variable], value_type))
    return changes


def set_user_environment(name, before, after, value_type):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                        winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as key:
        if winreg.QueryValueEx(key, name) != (before, value_type):
            raise MaintenanceError(f"User environment changed during maintenance: {name}")
        winreg.SetValueEx(key, name, 0, value_type, after)


def registered_environment_paths(entries):
    paths = []
    if os.name != "nt":
        return paths
    import winreg
    variables = {entry["installation"].get("environment") for entry in entries.values()} - {None}
    for name in variables:
        current = user_environment_value(name)
        if current and isinstance(current[0], str) and Path(current[0]).is_absolute():
            paths.append(Path(current[0]).resolve())
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                        r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment") as key:
        for name in variables:
            try:
                path, _ = winreg.QueryValueEx(key, name)
            except FileNotFoundError:
                continue
            if isinstance(path, str) and Path(path).is_absolute():
                paths.append(Path(path).resolve())
    return paths


def stage_dependency(name, entry, item, current, archive):
    installation = entry["installation"]
    target = destination(name, item, installation, current)
    allowed = Path(installation.get("root", target.parent)).absolute()
    if (not target.is_absolute() or not target.is_relative_to(allowed)
            or target.resolve() != target.absolute()):
        raise MaintenanceError(f"Installation escapes its configured root: {target}")
    return target, copy_stage(archive, target)


def install_dependencies(entries, updates, paths, files, server, operation, verify, *, prepared=None):
    if prepared is None:
        prepared = {
            name: stage_dependency(name, entries[name], item, paths[name], files[name])
            for name, item in updates.items()
        }
    targets = {name: prepared[name][0] for name in updates}
    staged = {name: prepared[name][1] for name in updates}
    java = staged.get("jdk") or paths.get("jdk")
    for name, item in updates.items():
        verify_payload(name, staged[name], item.version, java)
    provider_group = set(updates) & {"ghidra", "jdk", "jadx"}
    if provider_group:
        overrides = config_overrides(staged, entries)
        providers = ["ghidra", "jadx"] if "jdk" in staged else sorted(provider_group)
        executable = staged["node"] / "node.exe" if "node" in staged else server.launcher
        doctor(server, overrides, executable, providers)
        if "apktool" in entries:
            entry = entries["apktool"]["installation"]
            apktool = staged.get("apktool", Path(entry["path"]))
            if apktool.is_file():
                run([java / "bin/java.exe", "-jar", apktool, "--version"])
    settings = config_overrides(targets, entries)
    node = str(targets["node"] / "node.exe") if "node" in targets else None
    variables = owned_user_environment(settings, entries, paths)
    changes = {}
    if settings:
        changes["env"] = settings
    if node:
        changes["command"] = node
    proposed = list(client_config_edits(server.clients.values(), changes)) if changes else []
    backups = operation.path / "config"
    if proposed:
        backups.mkdir()
    documents = []
    binaries = []
    environment_changes = []
    operation.state_is("applying")
    try:
        for name, target in targets.items():
            previous = None
            if target.exists():
                if target != paths[name] or name not in {"adb", "apktool", "jadx"} or is_link(target):
                    raise MaintenanceError(f"Destination already exists: {target}")
                previous = target.with_name(f".{target.name}.mcp-backup-{operation.path.name}")
            change = {"name": name, "target": str(target), "backup": str(previous) if previous else None}
            operation.state["changes"].append(change)
            operation.save()
            if previous:
                if previous.exists():
                    raise MaintenanceError(f"Rollback path already exists: {previous}")
                target.rename(previous)
            binaries.append((target, previous, staged[name]))
            staged[name].rename(target)
            operation.event("installed", name=name, version=updates[name].version)
        for index, (path, original, updated) in enumerate(proposed):
            if path.read_bytes() != original:
                raise MaintenanceError(f"Client configuration changed during maintenance: {path}")
            backup = backups / f"{index}-{path.name}"
            write_atomic(backup, original)
            operation.state["changes"].append({"target": str(path), "backup": str(backup)})
            operation.save()
            documents.append((path, original, updated))
            write_atomic(path, updated)
        for variable, previous, desired, value_type in variables:
            operation.state["changes"].append({
                "user_environment": variable, "previous": previous, "target": desired, "type": value_type,
            })
            operation.save()
            set_user_environment(variable, previous, desired, value_type)
            environment_changes.append((variable, previous, desired, value_type))
        verify()
    except Exception as exc:  # Restore the live group before propagating the original failure.
        try:
            for variable, previous, desired, value_type in reversed(environment_changes):
                set_user_environment(variable, desired, previous, value_type)
            for path, original, updated in reversed(documents):
                current = path.read_bytes()
                if current == updated:
                    write_atomic(path, original)
                elif current != original:
                    raise MaintenanceError(f"Configuration changed after publication: {path}")
            for target, previous, payload in reversed(binaries):
                if target.exists():
                    target.rename(payload)
                if previous:
                    previous.rename(target)
        except (OSError, MaintenanceError) as rollback:
            operation.state_is("recovery_required")
            raise MaintenanceError(f"Rollback failed: {rollback}; see {operation.journal}") from exc
        operation.state_is("rolled_back")
        raise
    operation.state_is("committed")
    for name, target in targets.items():
        old = paths[name]
        if name == "node":
            continue
        if old == target:
            _, old, _ = next(move for move in binaries if move[0] == target)
        if old is not None:
            operation.register_retired(name, old, "rollback")
    return tuple(staged.values())


def clear_staging(payloads):
    for payload in payloads:
        parent = payload.parent
        if parent.name == "unpacked":
            parent.rmdir()
            parent = parent.parent
        parent.rmdir()


def read_journals(root):
    journals = []
    for path in sorted(root.glob("*/journal.json")):
        if is_link(path.parent) or is_link(path) or not path.is_file():
            raise MaintenanceError(f"Unsafe software update journal: {path}")
        journals.append((path, read_json(path)))
    return journals


def verify_record_path(path, entry, row, server_paths):
    if not path.is_absolute() or not path.exists() or path.resolve() != path or is_link(path):
        raise MaintenanceError(f"Recorded cleanup path is missing or unsafe: {path}")
    identity = path.stat()
    if (identity.st_dev, identity.st_ino) != (row["volume"], row["inode"]):
        raise MaintenanceError(f"Recorded cleanup path changed identity: {path}")
    installation = entry["installation"]
    if row["role"] == "npm":
        package = Path(row["package_path"])
        if (path.parent != package.parent or path.name == package.name
                or not re.fullmatch(r"\." + re.escape(package.name) + r"-[\w-]+", path.name)):
            raise MaintenanceError(f"Unverified npm displacement: {path}")
    elif row["name"] == "ghidra":
        if path.parent != Path(installation["root"]) or not re.fullmatch(r"ghidra_[\d.]+_PUBLIC", path.name):
            raise MaintenanceError(f"Unverified retired Ghidra directory: {path}")
    elif row["name"] == "jdk":
        version = re.fullmatch(r"jdk-(\d+)(?:\.\d+)+(?:\+\d+)?", path.name)
        if (not version or path.parent != Path(installation["rootPattern"].format(major=version[1]))):
            raise MaintenanceError(f"Unverified retired JDK directory: {path}")
    elif row["name"] == "jadx":
        names = r"(?:jadx-headless-mcp-[\d.]+-all\.jar|\.jadx-headless-mcp-[\d.]+-all\.jar\.mcp-backup-[\w-]+)"
        if path.parent != Path(installation["root"]) or not re.fullmatch(names, path.name):
            raise MaintenanceError(f"Unverified retired JADX package: {path}")
    elif row["name"] in {"adb", "apktool"}:
        live = Path(installation.get("path") or installation["root"])
        if path.parent != live.parent or not path.name.startswith(f".{live.name}.mcp-backup-"):
            raise MaintenanceError(f"Unverified retired {row['name']} backup: {path}")
    else:
        raise MaintenanceError(f"Unsupported cleanup record: {row['name']}")
    for active in server_paths:
        if active == path or active.is_relative_to(path):
            raise MaintenanceError(f"A current registration references {path}")
    if path.is_dir():
        for parent, directories, files in os.walk(path, followlinks=False):
            if any(is_link(Path(parent) / name) for name in [*directories, *files]):
                raise MaintenanceError(f"Old installation contains linked entries: {path}")


def recycle(path):
    shell = locate("powershell.exe")
    script = r"""
$ErrorActionPreference = 'Stop'
$p = $env:SKILLS_UPDATER_RECYCLE
if (-not [Environment]::UserInteractive) { throw 'Recycle Bin requires an interactive Windows session' }
$target = Get-Item -LiteralPath $p
$users = Get-CimInstance Win32_Process | Where-Object {
    $_.ProcessId -ne $PID -and (
        ($_.ExecutablePath -and $_.ExecutablePath.StartsWith($p, [StringComparison]::OrdinalIgnoreCase)) -or
        ($_.CommandLine -and $_.CommandLine.IndexOf($p, [StringComparison]::OrdinalIgnoreCase) -ge 0)
    )
}
if ($users) { throw 'A live process references the retired path' }
Add-Type -AssemblyName Microsoft.VisualBasic
if ($target.PSIsContainer) {
    [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory($p, 'OnlyErrorDialogs', 'SendToRecycleBin', 'ThrowException')
} else {
    [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile($p, 'OnlyErrorDialogs', 'SendToRecycleBin', 'ThrowException')
}
$name = $target.Name
$origin = Split-Path -LiteralPath $p
$bin = (New-Object -ComObject Shell.Application).NameSpace(10)
$item = $bin.Items() | Where-Object { $_.Name -eq $name -and $_.ExtendedProperty('System.Recycle.DeletedFrom') -eq $origin } | Select-Object -First 1
if (-not $item) { throw 'Original path moved, but Recycle Bin entry could not be verified' }
"""
    run([shell, "-NoProfile", "-NonInteractive", "-Command", script],
        env={**os.environ, "SKILLS_UPDATER_RECYCLE": str(path)}, timeout=60)
    if path.exists():
        raise MaintenanceError(f"Recycle Bin did not remove the original path: {path}")


def retained_configuration_paths(backups):
    from mcp_local import read_config

    protected = []
    for backup in backups:
        config = read_config(backup.read_bytes(), backup)
        registrations = config.get("mcp_servers", config.get("mcpServers", {}))
        for server in registrations.values():
            for value in server.get("env", {}).values():
                if isinstance(value, str) and Path(value).is_absolute():
                    protected.append(Path(value).resolve())
    return protected


def cleanup(root, entries, registered_paths, scope, event):
    journals = read_journals(root)
    latest_rollback = {}
    latest_configuration = []
    for filename, data in journals:
        if data["state"] != "committed":
            continue
        if any(row["role"] == "rollback" for row in data["retired"]):
            backups = [Path(change["backup"]) for change in data["changes"]
                       if change.get("backup") and Path(change["backup"]).parent == filename.parent / "config"]
            if backups:
                latest_configuration = backups
        for row in data["retired"]:
            if row["role"] == "rollback":
                latest_rollback[row["name"]] = filename
    protected_paths = [*registered_paths, *retained_configuration_paths(latest_configuration)]
    pending = []
    for filename, data in journals:
        if data["state"] != "committed":
            continue
        for row in data["retired"]:
            name = row["name"]
            if name not in scope or row.get("recycled") or row.get("absent") or name not in entries:
                continue
            if row["role"] == "rollback" and latest_rollback.get(name) == filename:
                continue
            path = Path(row["path"])
            if not path.exists():
                row["absent"] = True
                write_atomic(filename, json.dumps(data, indent=2).encode("utf-8"))
                event("cleanup_path_absent", name=name, path=str(path))
                continue
            try:
                verify_record_path(path, entries[name], row, protected_paths)
                recycle(path)
            except (OSError, MaintenanceError, ValueError, IndexError) as exc:
                pending.append({"name": name, "path": str(path), "reason": str(exc)})
                event("cleanup_pending", name=name, path=str(path))
                continue
            row["recycled"] = True
            write_atomic(filename, json.dumps(data, indent=2).encode("utf-8"))
            event("recycled", name=name, path=str(path))
    return pending
