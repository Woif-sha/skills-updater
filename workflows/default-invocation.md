# Default Invocation

Run `python scripts/maintain_all.py update --json` once. The Git Skill batch, REA, and CodeGraph make progress independently. The software tasks share a lock when installing to the same npm prefix or editing client configuration. Follow [maintain-mcp.md](maintain-mcp.md) for dependency maintenance.

Keep the invocation open. Stderr reports individual Skill results and retries, named MCP phases and results, and a combined status every 15 seconds. Report the final `skills` and `software` results, including applied changes, skips, failures and recovery paths. The command handles same-source retry for its Git and software downloads.
