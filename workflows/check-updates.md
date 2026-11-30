# Check Updates

1. Run `python scripts/check_updates.py --json`, adding `--skill <name>` for a named Skill. Apply the [retry policy](../SKILL.md#retry-policy) to eligible failed checks and classify the final JSON results.
2. For an all-entry check, run `python scripts/maintain_mcp.py check --json` once. For a named installed `reverse-engineer-anything` check, use `--entry rea` and preserve `local_only`. See [maintain-mcp.md](maintain-mcp.md).
3. Report the final status of each selected entry. This route ends after reporting.

For the Skill CLI, exit code `1` can indicate an available update, an error or an empty selection. Read JSON status to distinguish them.
