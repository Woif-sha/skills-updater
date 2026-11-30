# Maintain MCP Software

Read `~/.agents/skills/.mcp-list.json` through the software CLI. It is the local maintenance list for installed MCP servers, their dependencies and the clients that reference them.

```powershell
python scripts/maintain_mcp.py check --json
python scripts/maintain_mcp.py update --json
python scripts/maintain_mcp.py check --entry rea --json
python scripts/maintain_mcp.py update --entry codegraph --json
```

1. Choose `check` for read-only status and `update` when installation changes are authorized. Routine scope covers registered MCP servers. Use `--entry <name>` to select one server or explicitly maintain a dependency and its configured prerequisites. For a healthy REA installation, routine maintenance leaves Node, Ghidra, JDK, JADX, ADB, and Apktool alone. A REA upgrade checks the installed Node version against the target release's engine range before installation.
2. Run the software CLI once for the selected scope. An absent list skips software maintenance. A present invalid list or unverified installation is an error. A check reads local versions and release metadata and verifies the launch of an up-to-date REA server. It leaves installers, configuration and retired files untouched.
3. For updates, wait on that invocation. The CLI keeps up to four package download slots busy and starts the next package as a slot opens. With curl, a large package with HTTP range support uses up to 64 segments by default. With `download.idm` configured, IDM manages the connections for each package. The updater reports submission and verifies the closed output file in its own run directory under the configured cache. It removes an archive after verification and successful staging. Verified packages stage as they finish. ADB can install independently, and Java providers that are being updated publish together. Standard error carries concise phase updates and announces the temporary progress log in `progress_log_opened`. Read the temporary progress log at 15-second intervals during a standalone run. The full maintenance entry point emits a combined summary at the same interval. On exit, the operation removes the log. Standard output carries one JSON result array with the transaction journal path when an update was attempted.
4. Report each local and target version and the result. For updates, include the applied state, verification and cleanup outcomes. A fresh MCP process verifies the launcher. An already running client needs a reconnect before its live session is verified. Report errors from the owning installation without retrying through another source or package manager. A pending recovery journal identifies the changes and backups for the interrupted run. Resolve that run before applying another update.

For bundled-Skill-only refreshes, follow [maintain-rea.md](maintain-rea.md).

REA and CodeGraph use npmmirror for npm release metadata and package downloads. The owning npm installers verify package integrity.
