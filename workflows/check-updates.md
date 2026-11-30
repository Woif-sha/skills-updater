# Check Updates

1. For a full check, run `python scripts/maintain_all.py check --json` once. It checks Git Skills and MCP software concurrently.
2. For a named Skill, run `python scripts/check_updates.py --skill <name> --json`. For the installed `reverse-engineer-anything`, also check `python scripts/maintain_mcp.py check --entry rea --json` when its policy permits.
3. Report the final statuses. The full command emits periodic summaries on stderr and returns separate `skills` and `software` arrays.

For the named Skill CLI, exit code `1` can indicate an available update, an error or an empty selection. Read JSON status to distinguish them.
