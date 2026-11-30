---
name: skills-updater
description: >
  This skill should be used when the user says "skills-updater", "检查 skill 更新",
  "更新已安装的 skill", "从 GitHub 安装 skill", "初始化 Skill 管理", "同步 .skills-list.json",
  "这个 skill 是我自己写的，不要联网更新", "列出或清理 Intervention Record",
  "修复 skills-updater", "维护 .mcp-list.json 中的软件", "更新 REA", or
  "维护 CodeGraph". Covers Skill lifecycle under ~/.agents/skills, configured MCP
  software, updater-owned Intervention Records, and this updater.
---

# Agent Skills Manager

Manage the canonical Skill store at `~/.agents/skills`.

## Route Every Request

1. Read `routing.yaml`.
2. Apply its `routing_rules` and select the matching route or routes.
3. Read only `always_read`, each selected route's `required_reads`, and its `workflow`.
4. If no route matches, stop and state that the request is outside this Skill; do not guess a command.

Do not reuse the previous route after the user changes tasks.

## Canonical Safety Boundaries

These are the single normative definitions for every route. Operation workflows apply them; repair/review material explains implementation consequences without replacing them.

- **Payload and control data** — `.git` and `.openskills.json` are control data, never Skill payload. Payload signatures, validation, copies, merges, deletion, and rollback exclude them and reject links, traversal, and case-colliding names.
- **Local-only** — `updatePolicy: "local-only"` forbids every remote probe, stage, fetch, and update. Validate only the policy and metadata file safety; provenance fields are inert.
- **Git Skill provenance** — every remotely managed Skill requires explicit, consistent source, repository, subpath, mode and version identity. Missing or contradictory identity is an error. Use the configured repository, branch and installed base.
- **Software sources** — use the configured official source or one nominated mirror for the exact release asset. Verify the published digest before installation. Report source errors without switching source or installation method.
- **Software cleanup** — recycle only recorded, verified obsolete software artifacts after the replacement passes validation and the old path has no registration or process references. Preserve the last rollback group. Report occupied or restricted paths as pending and revisit them on the next update.
- **JSON** — JSON mode emits valid structured JSON for argument errors, operational failures, and success. Classify the structured result instead of treating an exit code as the result.

## Retry Policy

The Git Skill batch retries transient connection failures and inconclusive remote probes on the same source, branch, and update method while other sources proceed. Increase the delay between attempts and make at most three additional attempts per failed operation. Stop on success or a confirmed non-transient error such as denied access or invalid provenance.

Before repeating an update, use its structured result and installed state to confirm it failed before mutation or rolled back completely. Report committed results as applied. If a journal remains, report its path and stop, preserving the journal and metadata for recovery. If retries are exhausted, report the attempt count and last error.

For software metadata and assets, retry transient failures on the same source up to three times. For GitHub release metadata, honor rate-limit cooldowns and report when the requested wait exceeds the remaining five-minute budget.

## Rule Priority

`SKILL.md` → `rules/` → `workflows/` → `references/` → `README.md`.

## Scope

This Skill owns `~/.agents/skills` and updater-created records under `~/.agents/interventions`. The local `.mcp-list.json` selects existing MCP installations, dependencies and client integrations eligible for maintenance. REA and CodeGraph use their owning installation's official commands. Claude marketplaces, Skill recommendations and tool-specific mirror directories are outside this scope.
