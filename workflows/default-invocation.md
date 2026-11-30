# Default Invocation

Bare `skills-updater` means check first, then apply eligible updates.

1. Run `python scripts/check_updates.py --json`. Apply the [retry policy](../SKILL.md#retry-policy) to eligible failed checks using `--skill <name>`.
2. Run `python scripts/update_agent_skills.py --skill <name> --json` for each final `update_available` Skill result, using the same retry policy for eligible failures.
3. Run `python scripts/maintain_mcp.py update --json` once for the software listed in [maintain-mcp.md](maintain-mcp.md). This invocation checks software before applying updates and revisits pending cleanup.
4. Report the check result and each applied, skipped or failed action.

Keep `local_only` exclusions. A separate registry sync is only needed for an explicit sync request.
