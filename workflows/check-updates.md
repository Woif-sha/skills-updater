# Check Updates

Use this route for read-only update status.

## Run

```powershell
python scripts/check_updates.py --json
python scripts/check_updates.py --skill <name> --json
```

1. Match the user's scope exactly.
2. Run the JSON command. Apply the [retry policy](../SKILL.md#retry-policy) with `--skill <name>` for each eligible failed check. Use the final result for each entry.
3. Report `up_to_date`, `update_available`, `local_only`, `unknown_version`, and `error` separately.
4. If the selection includes `reverse-engineer-anything`, also follow the read-only check in [maintain-rea.md](maintain-rea.md).
5. For an all-entry check, also follow [maintain-codegraph.md](maintain-codegraph.md) if CodeGraph is installed or registered.
6. Stop after reporting. A check request does not authorize an update.

Exit code `1` means at least one update or error exists, or the selection was empty. Classify it from the JSON payload, never from the exit code alone.

For `local_only`, verify `remote_version` is `null`; no remote probe is permitted.
