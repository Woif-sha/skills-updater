# Close A Behavior Change

Use this gate after updater code, output contracts, routing, rules, or workflows change.

1. Recheck the request and applicable boundaries, then run `git diff --check`.
2. For instruction-only changes, walk through the affected scenarios. Validate routing structure, links, or Skill frontmatter when the corresponding contract changes.
3. For changes to runtime code, CLI output, or tests, run the affected tests with a 60-second process limit. Run the full suite when the impact cannot be narrowed reliably or a full-suite comparison is needed.
4. Exercise changed CLI contracts directly.
5. Review the diff for duplicated state, broad swallowing, hidden fallback, partial mutation, and dead files.
6. Run a short AAR: if a costly, reusable lesson is missing or stale, follow [update-rules.md](update-rules.md); otherwise add nothing.
