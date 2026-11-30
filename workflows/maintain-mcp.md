# Maintain MCP Software

Read `~/.agents/skills/.mcp-list.json` through the software CLI. It is the local maintenance list for installed MCP servers, their dependencies and the clients that reference them.

```powershell
python scripts/maintain_mcp.py check --json
python scripts/maintain_mcp.py update --json
python scripts/maintain_mcp.py check --entry rea --json
python scripts/maintain_mcp.py update --entry codegraph --json
```

1. Choose `check` for read-only status and `update` when installation changes are authorized. Use `--entry <name>` for a named server or dependency. Selecting REA includes its configured dependencies.
2. Run the software CLI once for the selected scope. An absent list skips software maintenance. A present invalid list or unverified installation is an error. A check reads local versions and release metadata without downloading installers, changing configuration or recycling files.
3. For updates, wait on that invocation. The CLI completes one package at a time. A large package with HTTP range support uses up to the configured download concurrency (64 by default). Standard error carries concise phase updates and announces the temporary progress log in `progress_log_opened`. Read that log while the operation is running. On exit, the operation removes the log. Standard output carries one JSON result array with the transaction journal path when an update was attempted.
4. Report each local and target version and the result. For updates, include the applied state, verification and cleanup outcomes. A fresh MCP process verifies the launcher. An already running client needs a reconnect before its live session is verified. Report errors from the owning installation without retrying through another source or package manager. A pending recovery journal identifies the changes and backups for the interrupted run. Resolve that run before applying another update.

For bundled-Skill-only refreshes, follow [maintain-rea.md](maintain-rea.md).
