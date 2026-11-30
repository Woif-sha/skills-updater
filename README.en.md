# Skills Updater

Maintain Skills under `~/.agents/skills` and installed MCP software from a local list.

[中文](README.md)

## Features

- Install a single Skill, a Skill Pack, or an OpenSpec-generated Skill from GitHub.
- Check every installed Skill or one named Skill for updates.
- Distinguish ordinary folders from Skills whose root is itself a Git worktree.
- Preserve local changes through a three-way merge or a transactional Git fast-forward.
- Permanently disable remote probing for self-authored Skills with `updatePolicy: "local-only"`.
- Keep automation output machine-readable with structured JSON.

## Requirements

- Python 3.10 or newer.
- Git.
- Network access to the GitHub repositories being installed or updated.
- Node.js and npm for OpenSpec-generated Skills and npm software maintenance.
- MCP software maintenance requires Python 3.11 or later. Managed archives use `curl` 7.84 or later by default. Up to four packages download concurrently, with up to 64 range requests per large package in curl mode.

The runtime uses only the Python standard library; no `pip install` step is required.

## Configure MCP Software

Place `.mcp-list.json` under `~/.agents/skills/` beside `.skills-list.json`. Record existing client registrations, software sources, installation locations and version policies. The CLI reads installed versions from the actual launchers and files.

This example selects an existing npm-global CodeGraph registration. Replace the path with your actual Codex config path.

```json
{
  "version": 1,
  "download": { "concurrency": 64, "concurrentAssets": 4 },
  "entries": {
    "codegraph": {
      "kind": "mcp",
      "source": {
        "type": "npm",
        "package": "@colbymchenry/codegraph",
        "repository": "https://github.com/colbymchenry/codegraph"
      },
      "versionPolicy": { "mode": "latest-stable" },
      "installation": { "method": "npm-global", "registeredLauncher": "codex" },
      "clients": {
        "codex": {
          "path": "C:/Users/example/.codex/config.toml",
          "serverKey": "mcp_servers.codegraph"
        }
      },
      "dependencies": []
    }
  }
}
```

On Windows, set `download.idm` to route managed archives through an existing IDM installation. Supply absolute `executable` and `cache` paths, for example `"idm": {"executable": "D:/Internet Download Manager/IDMan.exe", "cache": "E:/Cache"}` inside `download`. The cache must already exist. The updater uses its own subdirectory for each run and removes each verified archive after staging it for installation. IDM manages the download connections and its internal temporary files using its own settings.

Full checks and updates use `maintain_all.py check|update --json` to run the Git Skill batch and MCP software maintenance together. The CLI summarizes progress every 15 seconds. Checks inspect installed versions and release metadata. Updates download in parallel, verify the assets and apply changes in dependency order. Standard error announces the temporary progress log and phase changes. The updater removes the progress log when the operation exits. The final JSON reports verification, the transaction journal and cleanup.

Cleanup uses recorded ownership, exact paths and replacement verification. The latest rollback group is retained. If an old path is occupied or recycling is restricted, the next update checks it again. See the [software maintenance workflow](workflows/maintain-mcp.md).

## Install Skills Updater

The recommended layout is a clone under the canonical Skill directory with explicit metadata for the root Git worktree. The following PowerShell commands are for a new installation:

```powershell
$skillDir = Join-Path $HOME ".agents\skills\skills-updater"
New-Item -ItemType Directory -Force (Split-Path $skillDir) | Out-Null
git clone https://github.com/Woif-sha/skills-updater.git $skillDir
Set-Location $skillDir

$sha = git rev-parse HEAD
@'
import json
import sys
from pathlib import Path

metadata = {
    "source": "Woif-sha/skills-updater",
    "sourceType": "git",
    "repoUrl": "https://github.com/Woif-sha/skills-updater",
    "subpath": ".",
    "installedBaseVersion": sys.argv[1],
}
Path(".openskills.json").write_text(
    json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
    encoding="utf-8",
)
'@ | python - $sha

python scripts/sync_skills_registry.py --json
```

`.openskills.json` is local control data and is ignored by Git. Do not clone again over an existing installation. Enter the existing directory, verify its metadata and Git upstream, and sync the registry instead.

## Quick Start

The commands can be called from any directory:

```powershell
$updater = Join-Path $HOME ".agents\skills\skills-updater\scripts"

# Rebuild the local registry
python "$updater\sync_skills_registry.py" --json

# Check every Skill or one named Skill
python "$updater\maintain_all.py" check --json
python "$updater\check_updates.py" --skill zotero-paper-updater --json

# Run the update probe without applying changes
python "$updater\update_agent_skills.py" --check-only --json

# Update every Skill or one named Skill
python "$updater\maintain_all.py" update --json
python "$updater\update_agent_skills.py" --skill zotero-paper-updater --json

# Check registered software or update REA and its dependencies
python "$updater\maintain_mcp.py" check --json
python "$updater\maintain_mcp.py" update --entry rea --json

# Inventory Intervention Records (read-only by default)
python "$updater\manage_interventions.py" --json
```

The Skill check and update commands accept `--lang zh` or `--lang en` for human-readable output. Use `--json` for automation.

The Skill commands use `~/.agents/skills` as the canonical installation source. Regenerate `.skills-list.json` with the sync command after changing a Skill directory or `.openskills.json`.

### Install From GitHub

```powershell
# The repository root is one Skill
python "$updater\install_agent_skill.py" `
  --repo owner/repo --path . --name my-skill --json

# The Skill is in a repository subdirectory
python "$updater\install_agent_skill.py" `
  --repo owner/repo --path skills/my-skill --name my-skill --json

# The root repository is a Skill Pack containing skills/
python "$updater\install_agent_skill.py" `
  --repo owner/repo --type skill-pack --path . --json

# Generate one OpenSpec workflow Skill
python "$updater\install_agent_skill.py" `
  --repo Fission-AI/OpenSpec --source-type git-generated `
  --workflow-id explore --json
```

An existing destination, a non-GitHub source, an escaping path, or an incomplete source contract fails explicitly. The installer never overwrites the destination or guesses an alternative source.

## Self-Authored Skills: Disable Remote Updates

Declare the policy in the Skill root `.openskills.json`:

```json
{
  "source": "my-skill",
  "sourceType": "local",
  "updatePolicy": "local-only"
}
```

Existing Git provenance may remain; add only this field:

```json
{
  "updatePolicy": "local-only"
}
```

Keep the existing fields in the real file instead of replacing the whole file with the one-field example. The policy is reread inside the lock and before network, backup, and mutation boundaries:

- checks return `status: "local_only"`;
- updates return `action: "skipped_local"` and `applied: false`;
- `remote_version` remains `null`;
- no branch resolution, fetch, staging, backup, or update is attempted.

## Remote-Managed Metadata

A remotely managed entry requires an explicit, internally consistent source contract. An ordinary Git single-skill uses its actual repository-relative path as `subpath`:

```json
{
  "source": "owner/repo",
  "sourceType": "git",
  "repoUrl": "https://github.com/owner/repo",
  "subpath": "skills/my-skill",
  "installedBaseVersion": "the full 40-character Git commit SHA"
}
```

A root Skill Pack must use `sourceType: "git-pack"`:

```json
{
  "source": "owner/repo",
  "sourceType": "git-pack",
  "repoUrl": "https://github.com/owner/repo",
  "subpath": ".",
  "installedBaseVersion": "the full 40-character Git commit SHA"
}
```

An OpenSpec-generated Skill identifies its generator and workflow; its version comes from the generated `SKILL.md`:

```json
{
  "source": "Fission-AI/OpenSpec",
  "sourceType": "git-generated",
  "repoUrl": "https://github.com/Fission-AI/OpenSpec",
  "subpath": ".",
  "generator": "dist/core/shared/skill-generation.js",
  "workflowId": "explore"
}
```

- `installedBaseVersion` is the upstream base incorporated into the installed payload.
- Use `subpath: "."` when the repository root is the single-skill; a root Git worktree must use `.`.
- A root Git worktree gets its current version from local `HEAD` and requires an explicit `origin` upstream for the current branch.
- `sourceCommitSha` is no longer supported and is never used as a compatibility fallback.
- A non-Git folder without provenance stays `unmanaged / unknown_version`; it is never mapped to a guessed remote.

## Update Modes

| Local shape | Update path | Safety contract |
| --- | --- | --- |
| Root contains `.git` | Git worktree transaction | Requires an explicit upstream; clean behind branches may fast-forward; dirty, detached, or diverged states stop |
| Ordinary Skill folder | Snapshot three-way merge | Merges `base + local + remote` from the exact installed base; conflicts never overwrite local payload |
| Root repository contains `skills/` | Skill Pack Git transaction | Registers the repository once instead of splitting its child Skills |
| OpenSpec-generated Skill | Regenerate at an exact revision | Accepts only the configured repository, generator, and `workflowId` |

`.git` and `.openskills.json` are always control data and never enter signatures, merges, backups, copies, or deletion. Payload, Git, and metadata mutations use durable journals. Failures roll back; ambiguous recovery retains evidence and returns `error`.

## Intervention Record Retention And Cleanup

Content conflicts and updates whose recovery cannot be proven create records under `~/.agents/interventions`. A bare `manage_interventions.py` call only inventories records and returns stable artifact IDs, record types, resolution/recovery states, complete retention groups, and diagnostic references.

```powershell
python "$updater\manage_interventions.py" --resolve <artifact-id> --json
python "$updater\manage_interventions.py" --abandon <artifact-id> --json
python "$updater\manage_interventions.py" --validate <artifact-id> --json
python "$updater\manage_interventions.py" --cleanup <artifact-id> --json
```

Unresolved content conflicts never expire; marking one `resolved` or `abandoned` starts its 15-day retention period. A recovery-required record only references its original Diagnostic Journal and starts retention only after validation proves `committed` or `rolled_back`. Cleanup accepts one artifact ID and removes the complete retention group through a recoverable tombstone. Paths, globs, partial deletion, force, and default-all mutation are unsupported. Legacy `.backup-*` directories are never inventoried, migrated, or deleted.

## JSON Statuses And Exit Codes

Common `status` values:

- `up_to_date`: the installed Skill already incorporates the remote version.
- `update_available`: an applicable update exists.
- `local_only`: remote access is explicitly disabled.
- `unknown_version`: the local directory has insufficient provenance.
- `error`: state is unsafe, provenance conflicts, or an operation failed.

Common `action` values are `none`, `payload_merged`, `fast_forwarded`, `metadata_refreshed`, and `skipped_local`.

- `check_updates.py` exits `0` when no update or error exists, and `1` for an available update, an error, or an empty selection.
- Update, install, and sync commands exit `0` on success and `1` on operational failure.
- Argument errors exit `2`. With `--json`, stdout remains valid JSON and never includes argparse usage or a traceback.

## Project Layout

```text
SKILL.md          # compact entry point
routing.yaml      # canonical task-routing manifest
rules/            # stable invariants
workflows/        # intent-specific procedures
references/       # gotchas and code index
scripts/          # runtime implementation
tests/            # regression contract, never loaded at Skill runtime
```

[SKILL.md](SKILL.md) routes operational detail into `rules/`, `workflows/`, and `references/`. README contains the complete user-facing guide and is not part of the always-read route.

## Development Validation

Run the affected tests locally. The command below checks the Skill registry. The Windows GitHub Actions job runs the full suite on pull requests into `main` and pushes to `main`. [CI workflow](.github/workflows/tests.yml)

```powershell
python -m unittest discover -s tests -p 'test_skills_registry.py'
python -m compileall -q scripts tests
git diff --check
```

`tests/` must remain version-controlled to prevent regressions involving `.git` deletion, partial updates, concurrent metadata loss, ZIP path escape, and local-only network access. Only caches, coverage data, and temporary artifacts are ignored.

## License

MIT
