# Update Skills

1. For an all-entry update, run `python scripts/maintain_all.py update --json` once. For check-only scope, use `maintain_all.py check --json`.
2. For a named Skill, run `python scripts/update_agent_skills.py --skill <name> --json`. Add `--check-only` for check-only scope. For the installed `reverse-engineer-anything`, also use the corresponding `maintain_mcp.py` operation with `--entry rea` when its policy permits.
3. Monitor the full invocation's stderr summaries every 15 seconds. Report each action, applied state, committed version, and any error or retained recovery path.

Expected Skill actions include `none`, `skipped_local`, `metadata_refreshed`, `fast_forwarded` and `payload_merged`.
