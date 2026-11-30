# Maintain CodeGraph And Agent Integration

Use `python scripts/maintain_mcp.py check --entry codegraph --json` or the authorized `update` equivalent. Follow [maintain-mcp.md](maintain-mcp.md) for execution and reporting.

Resolve the CodeGraph registration to its actual launcher and the owning `@colbymchenry/codegraph` installation. A bare command that cannot resolve is a broken registration. For npm updates, the active prefix must own the launcher because the official updater invokes npm from PATH. CodeGraph carries its own analysis runtime.

The official updater can refresh all configured agents. Keep existing registration arguments, environment and timeout settings. Verify the new launcher and MCP handshake from a fresh process, then distinguish the existing client's reconnection from that result. A workspace without an index can expose no tools and still pass the handshake.
