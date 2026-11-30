# Script Map

Read this only when selecting or changing an implementation entry point.

## Commands

- `scripts/maintain_all.py` — run Git Skill and MCP maintenance concurrently, report combined progress and publish the final Skill registry.

- `scripts/check_updates.py` — refresh registry state, probe eligible remotes, emit human or JSON status.
- `scripts/update_agent_skills.py` — check and apply selected updates through snapshot, Git-worktree, or generated transactions.
- `scripts/maintain_mcp.py` — check or update installed MCP software from the local `.mcp-list.json`.
- `scripts/install_agent_skill.py` — validate, stage, and atomically install a GitHub Skill or pack.
- `scripts/sync_skills_registry.py` — rebuild `.skills-list.json` from installed folders and metadata without remote access.
- `scripts/manage_interventions.py` — inventory Intervention Records by default and explicitly resolve, validate, or clean one stable artifact ID.

## Libraries

- `scripts/skill_batch.py` — schedule Skill batches and share exact source observations and archives for one invocation.

- `scripts/agent_skill_updater.py` — payload boundary, provenance validation, remote resolution, merge, Git state machine, journals, rollback, and recovery.
- `scripts/interventions.py` — Intervention manifest validation, retention state, recovery validation, inventory, and tombstone cleanup.
- `scripts/skills_registry.py` — local detection, metadata validation, locking, and atomic registry writes.
- `scripts/i18n.py` — strict English/Chinese CLI strings.
- `scripts/mcp_sources.py` — software release identities, package digests and compatibility decisions.
- `scripts/mcp_local.py` — installed launcher ownership, version probes and scoped client configuration edits.
- `scripts/mcp_transfer.py` — monitored downloads, exact digest verification and safe archive extraction.
- `scripts/mcp_install.py` — staging, verification, rollback journals and retired software recycling.
- `scripts/stdio_utils.py` — Windows UTF-8 stdio configuration.

## Tests

`tests/` is regression coverage that must be included in the commit and is never imported by Skill runtime. Run:

```powershell
python -m unittest discover -s tests
```
