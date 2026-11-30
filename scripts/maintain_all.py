#!/usr/bin/env python3
"""Run full Skill and MCP maintenance together and report one result."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Empty, Queue

if __package__:
    from .stdio_utils import JsonArgumentParser, configure_windows_utf8_stdio
    from .update_agent_skills import publish_results
else:
    from stdio_utils import JsonArgumentParser, configure_windows_utf8_stdio
    from update_agent_skills import publish_results

SCRIPTS = Path(__file__).resolve().parent
STATUS_INTERVAL = 15


def emit(phase, **fields):
    print(json.dumps({"phase": phase, **fields}, ensure_ascii=False), file=sys.stderr, flush=True)


def failure(lane, message):
    return [{"name": f"__{lane}__", "status": "error", "error_message": message}]


def commands(operation):
    skills = [sys.executable, str(SCRIPTS / "update_agent_skills.py"), "--coordinated", "--json"]
    if operation == "check":
        skills.append("--check-only")
    return {
        "skills": skills,
        "software": [sys.executable, str(SCRIPTS / "maintain_mcp.py"), operation, "--json"],
    }


def watch_child(lane, command, events):
    try:
        with subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            env={**os.environ, "PYTHONUTF8": "1", "SKILLS_UPDATER_COORDINATED": "1"},
        ) as process:
            # Drain stdout independently. The child writes its final JSON in one large payload.
            with ThreadPoolExecutor(max_workers=1) as reader:
                stdout = reader.submit(process.stdout.read)
                diagnostic = ""
                for line in process.stderr:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        diagnostic = (diagnostic + line)[-1500:]
                        continue
                    if isinstance(event, dict) and isinstance(event.get("phase"), str):
                        events.put((lane, event))
                output = stdout.result()
                code = process.wait()
        try:
            rows = json.loads(output)
            if not isinstance(rows, list) or not all(isinstance(row, dict) and "status" in row for row in rows):
                raise ValueError("expected a JSON array of result objects")
        except ValueError as exc:
            rows = failure(lane, f"Maintenance process exited {code} with invalid output: {exc}. {diagnostic.strip()}")
        else:
            if code and not any(row["status"] in {"error", "blocked"} or row.get("cleanup_pending") for row in rows):
                rows.extend(failure(lane, f"Maintenance process exited {code}. {diagnostic.strip()}"))
    except OSError as exc:
        rows = failure(lane, f"Could not run maintenance process: {exc}")
    events.put((lane, {"phase": "lane_result", "rows": rows}))


def maintain(operation):
    events = Queue()
    reports = {}
    child_commands = commands(operation)
    active = {lane: "running" for lane in child_commands}
    software = {}
    skill_progress = {}
    active_skills = {}
    rea_finished = False
    published = False
    with ThreadPoolExecutor(max_workers=2) as pool:
        children = {lane: pool.submit(watch_child, lane, command, events)
                    for lane, command in child_commands.items()}
        emit("maintenance_started", lanes=list(children), status_interval_seconds=STATUS_INTERVAL)
        deadline = time.monotonic() + STATUS_INTERVAL
        while len(reports) < len(children):
            wait = max(0, deadline - time.monotonic())
            try:
                lane, event = events.get(timeout=wait)
            except Empty:
                for name, child in children.items():
                    if child.done() and child.exception() is not None:
                        child.result()
            else:
                phase = event["phase"]
                name = event.get("name")
                if phase == "lane_result":
                    reports[lane] = event["rows"]
                    active[lane] = "complete"
                    if lane == "software":
                        rea_finished = True
                    emit("lane_finished", lane=lane, total=len(event["rows"]),
                         errors=sum(row["status"] in {"error", "blocked"} for row in event["rows"]))
                elif lane == "skills":
                    if name and phase != "skill_result":
                        active_skills[name] = phase
                    if phase == "skill_result":
                        active_skills.pop(name, None)
                    skill_progress.update({key: event[key] for key in ("completed", "total") if key in event})
                    if phase in {"skill_retry", "skill_result"}:
                        emit(phase, lane=lane, **{key: value for key, value in event.items() if key != "phase"})
                elif name:
                    software[name] = {key: event[key] for key in (
                        "phase", "bytes_total", "bytes_downloaded", "bytes_per_second", "connections",
                        "attempt", "error_message", "status", "version", "local_version", "remote_version",
                        "elapsed_seconds", "retry_in_seconds", "log_path", "journal_path", "path", "reason",
                    ) if key in event}
                    if name == "rea" and phase == "software_result":
                        rea_finished = True
                    if phase in {"checking", "checking_release", "release_retry", "waiting_for_install_lock", "installing",
                                 "verifying_mcp", "software_result", "download_failed", "package_failed",
                                 "download_verified", "verified", "cleanup_pending"}:
                        emit(phase, lane=lane, **{key: value for key, value in event.items() if key != "phase"})
            if not published and rea_finished and "skills" in reports:
                # Only the REA-owned Skill needs the end of its software task.
                if any(not row.get("name", "").startswith("__") and row.get("entry_type") != "recovery"
                       for row in reports["skills"]):
                    publish_results(reports["skills"])
                published = True
            if time.monotonic() >= deadline and len(reports) < len(children):
                emit("maintenance_progress", lanes=active, skills={**skill_progress, "active": active_skills},
                     software=software)
                deadline = time.monotonic() + STATUS_INTERVAL
        for child in children.values():
            child.result()

    return {lane: reports[lane] for lane in children}


def cli():
    configure_windows_utf8_stdio()
    parser = JsonArgumentParser(
        description="Check or update all installed Skills and configured MCP software",
        json_error_factory=lambda message: {"skills": failure("arguments", message), "software": []},
    )
    parser.add_argument("operation", choices=("check", "update"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    result = maintain(args.operation)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for lane, rows in result.items():
            for row in rows:
                detail = row.get("error_message")
                print(f"{lane}/{row['name']}: {row['status']}" + (f" ({detail})" if detail else ""))
    return int(any(row["status"] in {"error", "blocked"} or row.get("cleanup_pending")
                   for rows in result.values() for row in rows))


if __name__ == "__main__":
    sys.exit(cli())
