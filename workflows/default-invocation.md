# Default Invocation

Bare `skills-updater` means check first, then update only entries reported as updateable.

1. Run `python scripts/check_updates.py --json`.
2. Classify the JSON result by status. Apply the [retry policy](../SKILL.md#retry-policy) to eligible failed checks using `python scripts/check_updates.py --skill <name> --json`. Use the final result for each entry.
3. Run `python scripts/update_agent_skills.py --skill <name> --json` for each `update_available` entry. Apply the same retry policy to update failures.
4. If `reverse-engineer-anything` is installed, also follow [maintain-rea.md](maintain-rea.md) with the same check-then-update scope.
5. If CodeGraph is installed or registered, also follow [maintain-codegraph.md](maintain-codegraph.md) with the same check-then-update scope.
6. Report the check result and each applied, skipped, or failed action.

Do not run a separate registry sync or override `local_only`.
