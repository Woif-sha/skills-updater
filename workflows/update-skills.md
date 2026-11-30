# Update Skills

1. Run `python scripts/update_agent_skills.py --json` for all Skills or add `--skill <name>` for one. If the requested scope is check-only, add `--check-only`. Apply the [retry policy](../SKILL.md#retry-policy) to eligible failures using the same scope.
2. For an all-entry update, run `python scripts/maintain_mcp.py update --json` once. For a named installed `reverse-engineer-anything` update, use `--entry rea` and preserve `local_only`. For check-only scope, use the software `check` command. See [maintain-mcp.md](maintain-mcp.md).
3. Report each action, applied state, committed version and error. Include retained backup or conflict paths when returned.

Expected Skill actions include `none`, `skipped_local`, `metadata_refreshed`, `fast_forwarded` and `payload_merged`.
