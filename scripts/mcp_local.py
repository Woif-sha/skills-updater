"""Installed MCP ownership, version probes, and scoped client edits."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import stat
import subprocess
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path


class MaintenanceError(RuntimeError):
    pass


class NotInstalled(MaintenanceError):
    pass


def records(items):
    result = {}
    for key, value in items:
        if key in result:
            raise MaintenanceError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=records)


def run(command, *, env=None, timeout=45):
    try:
        result = subprocess.run(
            [str(part) for part in command],
            env=env, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise MaintenanceError(f"Command timed out: {Path(command[0]).name}") from exc
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise MaintenanceError(
            f"{Path(command[0]).name} exited {result.returncode}: {detail[-700:]}"
        )
    return result.stdout


def path_from(value: str, *, directory=False) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise MaintenanceError(f"Expected an absolute installation path: {path}")
    if not (path.is_dir() if directory else path.is_file()):
        raise FileNotFoundError(path)
    return path.resolve(strict=True)


def locate(command: str) -> Path:
    if Path(command).is_absolute():
        return path_from(command)
    if Path(command).name != command:
        raise MaintenanceError(f"Expected a registered executable name: {command}")
    launcher = shutil.which(command)
    if not launcher:
        raise FileNotFoundError(command)
    return path_from(launcher)


def repository_url(value) -> str:
    if isinstance(value, dict):
        value = value.get("url")
    if not isinstance(value, str):
        raise MaintenanceError("Package repository is missing")
    return value.removeprefix("git+").removesuffix(".git").rstrip("/")


def package_metadata(root: Path, source: dict) -> dict:
    package = read_json(root / "package.json")
    if (package.get("name") != source["package"]
            or repository_url(package.get("repository")) != source["repository"].rstrip("/")):
        raise MaintenanceError(f"Unverified package ownership: {root}")
    return package


def is_link(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def read_config(raw: bytes, path: Path) -> dict:
    text = raw.decode("utf-8-sig")
    if path.suffix == ".toml":
        return tomllib.loads(text)
    if path.suffix == ".json":
        return json.loads(text, object_pairs_hook=records)
    raise MaintenanceError(f"Unsupported MCP configuration: {path}")


def lookup(data: dict, key: str):
    for part in key.split("."):
        data = data[part]
    return data


@dataclass(frozen=True)
class Client:
    name: str
    path: Path
    key: str
    raw: bytes
    settings: dict

    def with_settings(self, changes: dict) -> bytes:
        original = read_config(self.raw, self.path)
        expected = copy.deepcopy(original)
        target = lookup(expected, self.key)
        for key, value in changes.items():
            if key == "env":
                target.setdefault(key, {}).update(value)
            else:
                target[key] = value
        newline = "\r\n" if b"\r\n" in self.raw else "\n"
        bom = b"\xef\xbb\xbf" if self.raw.startswith(b"\xef\xbb\xbf") else b""
        if self.path.suffix == ".json":
            text = json.dumps(expected, ensure_ascii=False, indent=2)
            if self.raw.endswith(b"\n"):
                text += "\n"
            updated = bom + text.replace("\n", newline).encode("utf-8")
        else:
            text = self.raw.decode("utf-8-sig")
            fields = {key: value for key, value in changes.items() if key != "env"}
            edited = edit_toml_table(text, self.key, fields, newline)
            edited = edit_toml_table(edited, self.key + ".env", changes.get("env", {}), newline)
            updated = bom + edited.encode("utf-8")
        if read_config(updated, self.path) != expected:
            raise MaintenanceError(f"Cannot make a scoped edit to {self.path}")
        return updated


def client_config_edits(clients, changes):
    """Plan one replacement for each configuration file, including directory aliases."""
    files = {}
    for client in clients:
        path = client.path.parent.resolve(strict=True) / client.path.name
        original, registrations = files.setdefault(path, (client.raw, {}))
        if original != client.raw:
            raise MaintenanceError(f"Client configuration changed while reading registrations: {path}")
        registrations.setdefault(client.key, client)

    for path, (original, registrations) in files.items():
        updated = original
        for client in registrations.values():
            updated = replace(client, raw=updated).with_settings(changes)
        yield path, original, updated


def edit_toml_table(text, table, fields, newline):
    if not fields:
        return text
    lines = text.splitlines(keepends=True)
    header = re.compile(r"\s*\[" + re.escape(table) + r"\]\s*(?:#.*)?")
    starts = [index for index, line in enumerate(lines) if header.fullmatch(line.rstrip("\r\n"))]
    if len(starts) != 1:
        raise MaintenanceError(f"Expected one explicit TOML table [{table}]")
    start = starts[0] + 1
    end = next((i for i in range(start, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    for name, value in fields.items():
        key = re.compile(r"([ \t]*" + re.escape(name) + r"\s*=\s*).*")
        offsets = [i for i in range(start, end) if key.fullmatch(lines[i].rstrip("\r\n"))]
        if len(offsets) > 1:
            raise MaintenanceError(f"Ambiguous TOML key {table}.{name}")
        encoded = json.dumps(value, ensure_ascii=False)
        if offsets:
            index = offsets[0]
            prefix = key.fullmatch(lines[index].rstrip("\r\n")).group(1)
            lines[index] = prefix + encoded + newline
        else:
            if end > 0 and not lines[end - 1].endswith(("\n", "\r")):
                lines[end - 1] += newline
            lines.insert(end, f"{name} = {encoded}{newline}")
            end += 1
    return "".join(lines)


def load_clients(entry):
    clients = {}
    for name, configuration in entry["clients"].items():
        path = Path(configuration["path"])
        if not path.is_absolute():
            raise MaintenanceError(f"MCP configuration must be absolute: {path}")
        if not path.is_file():
            continue
        if is_link(path):
            raise MaintenanceError(f"MCP configuration is a filesystem link: {path}")
        raw = path.read_bytes()
        key = configuration["serverKey"]
        config = read_config(raw, path)
        try:
            registration = lookup(config, key)
        except KeyError:
            continue
        if not isinstance(registration, dict) or not isinstance(registration.get("command"), str):
            raise MaintenanceError(f"Invalid MCP registration {key}: {path}")
        clients[name] = Client(name, path, key, raw, registration)
    return clients


@dataclass(frozen=True)
class Server:
    launcher: Path
    package: Path
    version: str
    clients: dict[str, Client]
    start: tuple[str, ...]
    env: dict[str, str]

    def command(self, *args):
        return [*self.start, *args]

    def environment(self, changes=None):
        return {**os.environ, **self.env, **(changes or {})}


def server_installation(name: str, entry: dict) -> Server:
    clients = load_clients(entry)
    chosen = entry["installation"]["registeredLauncher"]
    if chosen not in clients:
        if clients:
            raise MaintenanceError(f"Registered {name} owner {chosen} is absent")
        raise NotInstalled(f"{name} is not registered")
    primary = clients[chosen].settings
    launcher = locate(primary["command"])
    args = primary.get("args", [])
    env = primary.get("env", {})
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise MaintenanceError(f"{name} arguments must be strings")
    if not isinstance(env, dict) or not all(isinstance(value, str) for value in env.values()):
        raise MaintenanceError(f"{name} environment must contain strings")
    source = entry["source"]
    if name == "rea":
        if not args or len(args) < 2 or args[1] != "mcp":
            raise MaintenanceError("Unexpected REA MCP launch arguments")
        entrypoint = path_from(args[0])
        root = entrypoint.parent.parent
        if entrypoint != root / "scripts" / "rea.mjs":
            raise MaintenanceError(f"Unverified REA entrypoint: {entrypoint}")
        start = (str(launcher), str(entrypoint))
        for client in clients.values():
            client_args = client.settings.get("args", [])
            if (not client_args or len(client_args) < 2 or client_args[1] != "mcp"
                    or path_from(client_args[0]) != entrypoint
                    or locate(client.settings["command"]) != launcher):
                raise MaintenanceError(f"REA registrations have different owners: {client.path}")
    elif name == "codegraph":
        root = (launcher.parent / "node_modules" / source["package"]).resolve()
        start = (str(launcher),)
    else:
        raise MaintenanceError(f"Unsupported MCP software: {name}")
    package = package_metadata(root, source)
    return Server(launcher, root, package["version"], clients, start, env)


def properties(text: str) -> dict[str, str]:
    result = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and not key.lstrip().startswith(("#", "!")):
            result[key.strip()] = value.strip().strip('"')
    return result


def version_in(output: str, pattern: str, software: str) -> str:
    match = re.search(pattern, output, flags=re.MULTILINE)
    if not match:
        raise MaintenanceError(f"Could not read the installed {software} version")
    return match.group(1)


def dependency_installation(name: str, entry: dict, rea: Server) -> tuple[str, Path]:
    install = entry["installation"]
    environment = install.get("environment")
    client_env = [client.settings.get("env", {}).get(environment) for client in rea.clients.values()]
    process_env = rea.environment()
    selected = process_env.get(environment) if environment else None
    if environment and any(
        value and Path(value).resolve() != Path(selected or value).resolve() for value in client_env
    ):
        raise MaintenanceError(f"REA clients have different {environment} paths")
    if name == "node":
        path = rea.launcher
        root = path_from(install["root"], directory=True)
        if path.parent.parent != root or not re.fullmatch(r"v\d+(?:\.\d+){2}", path.parent.name):
            raise MaintenanceError(f"REA Node is outside its configured nvm root: {path}")
        return version_in(run([path, "--version"]), r"^v([\d.]+)$", name), path
    if name == "ghidra":
        path = path_from(selected, directory=True) if selected else None
        if path is None:
            raise NotInstalled(f"{environment} is not configured")
        version = properties((path / "Ghidra" / "application.properties").read_text(encoding="utf-8"))
        return version["application.version"], path
    if name == "jdk":
        if not selected:
            raise NotInstalled(f"{environment} is not configured")
        path = path_from(selected, directory=True)
        version = properties((path / "release").read_text(encoding="utf-8"))
        return version["JAVA_RUNTIME_VERSION"].removesuffix("-LTS"), path
    if name == "jadx":
        if not selected:
            raise NotInstalled(f"{environment} is not configured")
        path = path_from(selected)
        return version_in(path.name, r"^jadx-headless-mcp-([\d.]+)-all\.jar$", name), path
    if name == "adb":
        path = path_from(install["executable"])
        launcher = locate(selected or "adb.exe")
        if path != launcher:
            raise MaintenanceError(f"ADB already points to a different executable: {launcher}")
        output = run([path, "version"])
        modern = re.search(r"^Version (\d+\.\d+\.\d+)(?:-\d+)?\s*$", output, re.MULTILINE)
        version = modern.group(1) if modern else version_in(
            output, r"^Android Debug Bridge version ([\d.]+)", name
        )
        return version, path.parent
    if name == "apktool":
        path = path_from(install["path"])
        launcher = path_from(install["launcher"])
        if selected and path_from(selected) != launcher:
            raise MaintenanceError(f"Apktool already points to a different launcher: {selected}")
        version = version_in(run([launcher, "--version"], env=process_env), r"^([\d.]+)\s*$", name)
        return version, path
    raise MaintenanceError(f"Unsupported dependency: {name}")
