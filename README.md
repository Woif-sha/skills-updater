# Agent Skills Manager｜跨助手统一管理 Skill

把 Skill 集中放在 `~/.agents/skills`，让多个 AI 助手共用同一份。从 GitHub 安装、编辑或更新一次，已接入的助手就能读取同一份文件。你可以先看哪些 Skill 有更新，再决定更新哪些，也可以把自己写的 Skill 设为仅本地。

[English](README.en.md)

## 安装并初始化

需要 Git、Python 3.10 或更新版本，以及访问 GitHub 的网络连接。以下是 Windows PowerShell 的首次安装步骤。

```powershell
$skillDir = Join-Path $HOME ".agents\skills\skills-updater"
New-Item -ItemType Directory -Force (Split-Path $skillDir) | Out-Null
git clone https://github.com/Woif-sha/skills-updater.git $skillDir
if ($LASTEXITCODE -ne 0) { throw "克隆失败" }
python "$skillDir\scripts\sync_skills_registry.py" --init-self
```

克隆后手动初始化一次即可。命令会自动记录这次克隆的来源和提交，并生成本地 Skill 清单。已登记的安装可以在原目录重复运行该命令，已有的来源配置和更新基线会保留。

## 第一次检查更新

在已经加载此 Skill 的助手里说「检查已安装的 Skill 有哪些更新」，也可以直接运行：

```powershell
$updater = Join-Path $HOME ".agents\skills\skills-updater\scripts"
python "$updater\check_updates.py"
```

检查会显示哪些 Skill 可更新。确认后，可以说「更新已安装的 Skill」，或运行 `python "$updater\update_agent_skills.py"`。直接调用 `skills-updater` 会检查并应用可用更新。

## 接入其他助手

让各助手直接读取共享目录，或在助手自己的 Skill 目录下为具体 Skill 建目录链接。工具在 `~/.agents/skills` 中安装和更新文件。下面是本项目在 Windows 上验证过的接入方式。

| 助手 | 如何读取共享 Skill | 已验证的可选 MCP |
| --- | --- | --- |
| Codex | 直接读取 `~/.agents/skills` | REA、CodeGraph |
| WorkBuddy | 从自己的 Skill 目录通过 Windows 目录联接读取 | REA |

共验证了 **2 个 MCP 服务**。WorkBuddy 的链接可以按需创建。例如，安装好管理工具后，在 WorkBuddy 目录下添加它的入口：

```powershell
$workbuddySkills = Join-Path $HOME ".workbuddy\skills"
New-Item -ItemType Directory -Force $workbuddySkills | Out-Null
New-Item -ItemType Junction -Path (Join-Path $workbuddySkills "skills-updater") `
  -Target (Join-Path $HOME ".agents\skills\skills-updater")
```

已有同名目录时，先确认里面是否有自己的修改，再决定如何接入。

## 共享目录里的两份清单

| 文件 | 用途 | 如何维护 |
| --- | --- | --- |
| `.skills-list.json` | 记录已安装的 Skill、来源、版本和检查状态 | 初始化或检查时自动生成。手动增删目录后可运行 `sync_skills_registry.py` 刷新。 |
| `.mcp-list.json` | 为可选 MCP 维护指定本机已有的服务、客户端配置、安装路径和版本策略 | 启用该功能时按本机配置填写。 |

## 从 GitHub 安装

```powershell
# 仓库根目录就是一个 Skill
python "$updater\install_agent_skill.py" `
  --repo owner/repo --path . --name my-skill --json

# Skill 位于仓库子目录
python "$updater\install_agent_skill.py" `
  --repo owner/repo --path skills/my-skill --name my-skill --json

# 根仓库是包含 skills/ 的 Skill Pack
python "$updater\install_agent_skill.py" `
  --repo owner/repo --type skill-pack --path . --json

# 从 OpenSpec 生成指定 workflow Skill
python "$updater\install_agent_skill.py" `
  --repo Fission-AI/OpenSpec --source-type git-generated `
  --workflow-id explore --json
```

OpenSpec 生成型 Skill 需要 Node.js 和 npm。安装命令会验证 GitHub 来源和目标路径，请使用尚未存在的目标目录。

## 自编 Skill：永久禁止远端更新

在该 Skill 根目录的 `.openskills.json` 中显式写入：

```json
{
  "source": "my-skill",
  "sourceType": "local",
  "updatePolicy": "local-only"
}
```

已有 Git provenance 可以保留，只需增加：

```json
{
  "updatePolicy": "local-only"
}
```

实际文件应保留原有字段，而不是用上面的单字段示例覆盖整个文件。该策略会在锁内以及网络、备份和变更边界前重新读取：

- 检查结果为 `status: "local_only"`；
- 更新结果为 `action: "skipped_local"`、`applied: false`；
- `remote_version` 始终为 `null`；
- 不解析远端分支，不 fetch，不暂存，不备份，也不尝试更新。

## 可选 MCP 维护

MCP 维护需要 Python 3.11 或更新版本和 npm。以 curl 下载独立安装包时需要 curl 7.84 或更新版本。

把 `.mcp-list.json` 放在 `~/.agents/skills/`，作为与 `.skills-list.json` 并列的本地配置。填写现有客户端注册路径、软件发布来源、安装位置和版本策略。脚本从实际安装读取当前版本。可参考 [CodeGraph 配置示例](README.en.md#optional-mcp-maintenance)。

Windows 可以配置 `download.idm`，通过本机 IDM 下载安装包。在 `download` 中加入 `"idm": {"executable": "D:/Internet Download Manager/IDMan.exe", "cache": "E:/Cache"}`，路径均为绝对路径，且缓存目录须已存在。更新器每次使用独立子目录，安装包校验并完成暂存后删除。IDM 按自身设置管理连接数和内部临时分段。

全量检查与更新使用 `maintain_all.py check|update --json`，同时运行 Git Skill 与 MCP 软件维护，每 15 秒汇总进度。例行维护只检查已经登记的 MCP 服务。REA 依赖通过 `--entry` 按需维护。软件更新并发下载，校验后再应用并验证。软件单独运行时，标准错误会报告临时进度日志路径。更新结束时清理进度日志，最终 JSON 附带事务记录和回收结果。

旧版本回收以更新记录中的安装归属、确切路径和验证结果为准。最近一组可回退版本继续保留。回收受路径占用或权限阻止时，后续更新调用会复查。参见 [软件维护流程](workflows/maintain-mcp.md)。

## 远端管理元数据

远端管理项必须使用明确且相互一致的来源契约。普通 Git single-skill 的 `subpath` 应填写它在仓库内的实际相对路径：

```json
{
  "source": "owner/repo",
  "sourceType": "git",
  "repoUrl": "https://github.com/owner/repo",
  "subpath": "skills/my-skill",
  "installedBaseVersion": "完整的 40 位 Git commit SHA"
}
```

根仓库是 Skill Pack 时，`sourceType` 必须为 `git-pack`：

```json
{
  "source": "owner/repo",
  "sourceType": "git-pack",
  "repoUrl": "https://github.com/owner/repo",
  "subpath": ".",
  "installedBaseVersion": "完整的 40 位 Git commit SHA"
}
```

OpenSpec 生成型 Skill 使用生成器和 workflow 标识，版本来自生成后的 `SKILL.md`：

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

- `installedBaseVersion` 是上次纳入本地内容的上游基线。
- 仓库根目录就是 single-skill 时，`subpath` 使用 `.`；根 Git 工作树必须使用 `.`。
- 根 Git 工作树的当前版本来自本地 `HEAD`，并要求当前分支有显式 `origin` upstream。
- `sourceCommitSha` 已停止支持；不会把它当作兼容字段兜底。
- 不含 `.git` 且缺少来源信息的目录保持 `unmanaged / unknown_version`，不会被猜测成远端 Skill。

## 更新模式

| 本地形态 | 更新方式 | 安全约束 |
| --- | --- | --- |
| 根目录含 `.git` | Git 工作树事务 | 只允许显式 upstream；干净且 behind 时 fast-forward；dirty、detached 或 diverged 时停止 |
| 普通 Skill 目录 | Snapshot 三方合并 | 使用精确安装基线合并 `base + local + remote`；冲突不覆盖本地内容 |
| 根目录含 `skills/` 的仓库 | Skill Pack Git 事务 | 整个仓库作为一个注册项，不拆分子 Skill |
| OpenSpec 生成型 Skill | 精确 revision 重新生成 | 只接受规定的仓库、generator 和 `workflowId` |

`.git` 和 `.openskills.json` 始终是控制数据，不参与签名、合并、备份、复制或删除。载荷、Git 和元数据变更都有持久化 journal；失败时回滚，无法证明安全时保留恢复数据并返回 `error`。

## Intervention Record 保留与清理

内容冲突和无法证明恢复结果的更新会在 `~/.agents/interventions` 留下记录。裸调用 `manage_interventions.py` 只执行 inventory；它返回稳定 artifact ID、记录类型、resolution/recovery state、完整 retention group 和诊断引用。

```powershell
python "$updater\manage_interventions.py" --resolve <artifact-id> --json
python "$updater\manage_interventions.py" --abandon <artifact-id> --json
python "$updater\manage_interventions.py" --validate <artifact-id> --json
python "$updater\manage_interventions.py" --cleanup <artifact-id> --json
```

未解决的内容冲突不会过期；标记 `resolved` 或 `abandoned` 后开始 15 天保留。recovery-required 记录只引用原 Diagnostic Journal，只有验证得到 `committed` 或 `rolled_back` 后才开始保留。cleanup 仅接受一个 artifact ID，并通过可恢复 tombstone 删除完整 retention group；路径、glob、partial、force 和默认全选都不受支持。旧 `.backup-*` 不进入 inventory，也不会被迁移或删除。

## JSON 状态和退出码

常见 `status`：

- `up_to_date`：本地已包含远端版本。
- `update_available`：存在可应用更新。
- `local_only`：明确禁止远端访问。
- `unknown_version`：本地目录没有足够 provenance。
- `error`：状态不安全、来源矛盾或操作失败。

常见 `action`：`none`、`payload_merged`、`fast_forwarded`、`metadata_refreshed`、`skipped_local`。

- `check_updates.py`：无更新且无错误时退出 `0`；存在更新、错误或空选择时退出 `1`。
- 更新、安装和同步脚本：成功退出 `0`，操作错误退出 `1`。
- 所有脚本的参数解析错误退出 `2`；使用 `--json` 时 stdout 仍是合法 JSON，不输出 argparse usage 或 traceback。

## 项目结构

```text
SKILL.md          # 轻量入口
routing.yaml      # 唯一任务路由表
rules/            # 稳定不变量
workflows/        # 按用户意图拆分的步骤
references/       # gotchas 与代码索引
scripts/          # 运行时代码
tests/            # 回归规范，不参与 Skill 运行时加载
```

详细执行约束由 [SKILL.md](SKILL.md) 路由到 `rules/`、`workflows/` 和 `references/`。README 负责面向使用者的完整说明，不属于常驻路由。

## 开发验证

本地运行与改动相关的用例。下面以 Skill 注册表为例。GitHub Actions 的 Windows 作业在发往 `main` 的 PR 和推送到 `main` 时运行全量测试。[CI 工作流](.github/workflows/tests.yml)

```powershell
python -m unittest discover -s tests -p 'test_skills_registry.py'
python -m compileall -q scripts tests
git diff --check
```

`tests/` 必须纳入版本控制，用来防止 `.git` 误删、部分更新、并发元数据覆盖、ZIP 路径逃逸和 local-only 联网等缺陷再次出现。只有缓存、覆盖率和临时产物会被忽略。

## License

MIT
