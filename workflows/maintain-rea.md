# Maintain REA And Its Bundled Skill

Preserve the installed `reverse-engineer-anything` Skill's `local-only` policy before probing or changing REA. For an explicit bundled-Skill-only request, go directly to [Refresh Only The Bundled Skill](#refresh-only-the-bundled-skill). Otherwise use `python scripts/maintain_mcp.py check --entry rea --json` or the authorized `update` equivalent. Follow [maintain-mcp.md](maintain-mcp.md) for execution and reporting.

The configured client launchers establish ownership of the REA npm installation. On Windows, Codex and WorkBuddy share the verified system nvm installation. WorkBuddy and WorkBuddy AI keep their existing registration fields and provider settings. An owner, version or compatibility error requires a matching installation to be established before retrying.

For an explicit dependency operation, the version of the actual REA npm installation determines the JADX pin and its Ghidra compatibility. The selected Ghidra version determines the JDK range. Recheck the related REA providers before activating a new Java path. Coordinate any nvm change with the npm prefix used by CodeGraph. Verify the configured launchers and Skill copies, then verify the live connections after the clients reconnect.

For inventory, the shared copy can declare `sourceType: "rea-bundled"` in `.openskills.json` with `source`, `repoUrl` and the repository subpath `.agents/skills/reverse-engineer-anything`. The registry reads the Skill version from `metadata.version` and validates the installed files against the registered package. REA owns any refresh of the payload.

## Refresh Only The Bundled Skill

For an explicit Skill-only refresh, resolve the REA package from its configured launcher and verify its ownership. From that same installation, preview `rea setup --skill-client CLIENT --dry-run --json`, then apply the reviewed scope with `--yes --json`. Verify the copies against the owning package. This route limits mutation to the selected existing Skill destinations.
