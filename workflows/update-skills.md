# Update Skills

Use this route only when the user authorizes updating all entries or one named entry.

## Run

```powershell
python scripts/update_agent_skills.py --json
python scripts/update_agent_skills.py --skill <name> --json
python scripts/update_agent_skills.py --skill <name> --check-only --json
```

1. Preserve the user's exact selection.
2. Use `--check-only` only when mutation was not authorized.
3. Run the initial command and interpret each structured item. Apply the [retry policy](../SKILL.md#retry-policy) with `--skill <name>` for each eligible failure. Retain `--check-only` when selected.
4. If the selection includes `reverse-engineer-anything`, also follow [maintain-rea.md](maintain-rea.md), preserving `--check-only` when selected.
5. For an all-entry update, also follow [maintain-codegraph.md](maintain-codegraph.md) if CodeGraph is installed or registered, preserving `--check-only` when selected.
6. Report `action`, `applied`, committed version, errors, and any backup or conflict path.

Expected actions include `none`, `skipped_local`, `metadata_refreshed`, `fast_forwarded`, and `payload_merged`. A local-only item must be `skipped_local` with `applied: false`.
