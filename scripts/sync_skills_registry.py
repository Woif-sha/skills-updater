#!/usr/bin/env python3
"""Rescan ~/.agents/skills and rewrite .skills-list.json."""

from __future__ import annotations

import json
import os
import sys

from pathlib import Path

if __package__:
    from .agent_skill_updater import (
        AgentSkillUpdaterError, _git_output, _git_remote_ref, _git_tracked_control_paths,
        _git_worktree_has_payload_changes, _validate_skill_payload, _validate_skill_root,
        get_agent_skills_dir, skill_update_lock,
    )
    from .install_agent_skill import _write_skill_metadata
    from .skills_registry import detect_registry_entry, get_git_remote_url, get_registry_path, sync_registry
    from .stdio_utils import JsonArgumentParser, configure_windows_utf8_stdio
else:
    sys.path.insert(0, str(Path(__file__).parent))
    from agent_skill_updater import (  # noqa: E402
        AgentSkillUpdaterError, _git_output, _git_remote_ref, _git_tracked_control_paths,
        _git_worktree_has_payload_changes, _validate_skill_payload, _validate_skill_root,
        get_agent_skills_dir, skill_update_lock,
    )
    from install_agent_skill import _write_skill_metadata  # noqa: E402
    from skills_registry import detect_registry_entry, get_git_remote_url, get_registry_path, sync_registry  # noqa: E402
    from stdio_utils import JsonArgumentParser, configure_windows_utf8_stdio  # noqa: E402


configure_windows_utf8_stdio()
UPDATER_REPOSITORY = "https://github.com/Woif-sha/skills-updater"


def initialize_self(skills_root: Path) -> None:
    checkout = skills_root / "skills-updater"
    _validate_skill_root(checkout)
    if checkout.resolve() != Path(__file__).resolve().parents[1]:
        raise AgentSkillUpdaterError(f"Run initialization from the installed checkout: {checkout}")
    with skill_update_lock(checkout):
        if os.path.lexists(checkout / ".openskills.json"):
            entry = detect_registry_entry(checkout)
            if entry is None:
                raise AgentSkillUpdaterError(f"No Skill found in {checkout}")
            if entry.get("metadataError"):
                raise AgentSkillUpdaterError(entry["metadataError"])
            return

        if get_git_remote_url(checkout) != UPDATER_REPOSITORY:
            raise AgentSkillUpdaterError(f"Initialization requires origin {UPDATER_REPOSITORY}")
        branch = _git_output(checkout, ["symbolic-ref", "--short", "HEAD"])
        upstream_ref = _git_remote_ref(checkout, branch)
        head = _git_output(checkout, ["rev-parse", "--verify", "HEAD^{commit}"])
        upstream = _git_output(checkout, ["rev-parse", "--verify", f"{upstream_ref}^{{commit}}"])
        if head != upstream or _git_worktree_has_payload_changes(checkout):
            raise AgentSkillUpdaterError("Initialization requires a clean checkout at its local origin upstream.")
        if _git_tracked_control_paths(checkout, head):
            raise AgentSkillUpdaterError("Initialization requires updater control files to be outside Git.")
        _validate_skill_payload(checkout, entry_type="single-skill")
        _write_skill_metadata(checkout, UPDATER_REPOSITORY, ".", "git", None, installed_version=head)


def main() -> None:
    parser = JsonArgumentParser(
        description="Refresh ~/.agents/skills/.skills-list.json",
        json_error_factory=lambda message: {
            "status": "error",
            "error_message": message,
        },
    )
    parser.add_argument("--init-self", action="store_true", help="Register a fresh skills-updater checkout")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    args = parser.parse_args()

    skills_root = get_agent_skills_dir()
    if args.init_self:
        initialize_self(skills_root)
    registry = sync_registry(skills_root)
    if args.json:
        print(json.dumps(registry, indent=2, ensure_ascii=False))
    else:
        print(f"Registry synced: {get_registry_path(skills_root)}")
        print(f"Entries: {len(registry['entries'])}")


def _run_cli() -> None:
    try:
        main()
    except (AgentSkillUpdaterError, OSError, ValueError) as exc:
        if "--json" in sys.argv[1:]:
            print(
                json.dumps(
                    {
                        "status": "error",
                        "error_message": str(exc),
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    _run_cli()
