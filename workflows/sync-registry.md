# Sync Registry

For first-time setup after cloning the official checkout into `~/.agents/skills/skills-updater`, run:

```powershell
python scripts/sync_skills_registry.py --init-self --json
```

This records the current commit of the clean checkout at its local origin upstream and refreshes the registry. Existing source metadata is preserved. For other manual Skill folder or metadata changes, use the regular sync:

```powershell
python scripts/sync_skills_registry.py --json
```

1. Run the command once.
2. Confirm the generated registry path and entry count.
3. For a named Skill, inspect its derived `entryType`, `updateMode`, `managed`, `installedBaseVersion`, and `metadataError`.
4. If metadata is invalid, report the exact error and fix the source metadata; do not patch `.skills-list.json`.

This route performs no remote probe.

If the generated registry itself has an unsupported schema, stop and request explicit authorization to remove it before regenerating; do not silently discard its contents.
