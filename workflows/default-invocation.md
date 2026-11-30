# Default Invocation

Run `python scripts/maintain_all.py update --json` once. It checks and updates the Git Skill batch and registered MCP software concurrently.

Keep the invocation open. Stderr reports major events and a combined status every 15 seconds. Report the final `skills` and `software` results, including applied changes, skips, failures and recovery paths. The command handles same-source retry for its Git and software downloads.
