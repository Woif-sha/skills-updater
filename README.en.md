# Agent Skills Manager

Keep one copy of your Skills in `~/.agents/skills` and share it across AI assistants. Install, edit, or update a Skill in one place, and every connected assistant reads the same files. Check for updates before applying them, and keep self-authored Skills local if you prefer.

[中文](README.md)

## Installation

You need Git, Python 3.10 or later, and access to GitHub. For a fresh installation on Windows, run these commands in PowerShell:

```powershell
$skillDir = Join-Path $HOME ".agents\skills\skills-updater"
New-Item -ItemType Directory -Force (Split-Path $skillDir) | Out-Null
git clone https://github.com/Woif-sha/skills-updater.git $skillDir
if ($LASTEXITCODE -ne 0) { throw "Clone failed" }
python "$skillDir\scripts\sync_skills_registry.py" --init-self
```

Run initialization once after cloning. It records the checkout's source and commit and generates the local Skill registry. For a registered installation, you can rerun the command to refresh the registry. It preserves the existing source metadata and update baseline.

## Your first update check

In an assistant that has loaded this Skill, ask “Check my installed Skills for updates.” You can also run:

```powershell
$updater = Join-Path $HOME ".agents\skills\skills-updater\scripts"
python "$updater\check_updates.py"
```

Review the result, then ask “Update my installed Skills” or run `python "$updater\update_agent_skills.py"`. Invoking `skills-updater` on its own checks and applies available updates.

## Connecting assistants

An assistant can read the shared directory directly or use directory links from its own Skill directory. The manager installs and updates files in `~/.agents/skills`. The following setups have been verified on Windows.

| Assistant | How it reads shared Skills | Verified optional MCPs |
| --- | --- | --- |
| Codex | Reads `~/.agents/skills` directly | REA, CodeGraph |
| WorkBuddy | Uses Windows directory junctions from its own Skill directory | REA |

Two MCP services have been verified. For example, add an entry for this manager to WorkBuddy after installation:

```powershell
$workbuddySkills = Join-Path $HOME ".workbuddy\skills"
New-Item -ItemType Directory -Force $workbuddySkills | Out-Null
New-Item -ItemType Junction -Path (Join-Path $workbuddySkills "skills-updater") `
  -Target (Join-Path $HOME ".agents\skills\skills-updater")
```

If a directory with that name already exists, check it for local edits before linking it.

## The two local lists

| File | Purpose | How it is maintained |
| --- | --- | --- |
| `.skills-list.json` | Lists installed Skills, sources, versions, and check results | Generated during initialization or update checks. Run `sync_skills_registry.py` after manually adding or removing directories. |
| `.mcp-list.json` | Selects the installed services, client configurations, installation paths, and version policies for optional MCP maintenance | Supply this file for your machine when enabling MCP maintenance. |

## Install From GitHub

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

OpenSpec-generated Skills require Node.js and npm. The installer verifies the GitHub source and destination path. Choose a destination directory that does not exist.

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

## Optional MCP maintenance

MCP maintenance requires Python 3.11 or later and npm. Downloads of standalone packages through curl require curl 7.84 or later.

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

Full checks and updates use `maintain_all.py check|update --json` to run the Git Skill batch and MCP software maintenance together. The CLI summarizes progress every 15 seconds. Routine maintenance covers registered MCP servers. Select REA dependencies with `--entry` when they need maintenance. Standard error announces the temporary progress log and phase changes. The updater removes the progress log when the operation exits. The final JSON reports verification, the transaction journal and cleanup.

Cleanup uses recorded ownership, exact paths and replacement verification. The latest rollback group is retained. If an old path is occupied or recycling is restricted, the next update checks it again. See the [software maintenance workflow](workflows/maintain-mcp.md).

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
