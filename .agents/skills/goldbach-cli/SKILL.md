---
name: goldbach-cli
description: >-
  在 Goldbach 平台用 CLI 查题、取 Lean 模板、证明或反驳、检查并私密提交文件或 Git 分支、查回执、管理认领和阅读审阅。适用于 L- 任务、goldbach-cli、gb 或 MCP 工具用法排错。Use for solving and submitting existing Goldbach tasks. 新建研究台用 goldbach-desk-launch，拆题和批量发题用 goldbach-research-loop。
---

# 解已有任务

先按用户目标决定停在哪一步。查题只读，验稿到预检为止。用户要求解决某题时保留指定的题号、研究台和方向。上传、认领、切换进度、撤回、公开发言或标记难题都要在用户授权范围内。未获接收的证明保持私密，不推送证明分支或开公开 PR。

## 找到正确的入口

- 已安装时用 `goldbach-cli doctor`、`goldbach-cli --help` 和相关子命令的 `--help`。`doctor` 只检查本机，显示的凭据存在性不代表服务器已认可。
- 源码方式需要 Python 3.10+。在 CLI 仓库运行 `python goldbach_cli.py --help`。到别处工作时，把示例中的 `goldbach-cli` 换为 `python` 加已确认的脚本绝对路径，路径有空格要加引号。`python -m goldbach_cli` 需要该包在当前解释器可见。`gb` 仅等价于 `goldbach-cli v3`。
- 不要把 CLI 仓库当成证明仓库。单文件和压缩包不要求 Git。Git 提交流程在 `goldbach-proofs` 根目录运行，先读项目的 `AGENTS.md`，检查工作区、分支和 `origin/main`。
- `goldbach-cli mcp --list-tools` 离线列出工具。用 `goldbach-cli mcp --tool goldbach_list_task_exchange` 或 `goldbach_rate_task` 查看输入和读写标记。本地 `mcp` 为 stdio 服务，远程 Streamable HTTP MCP 为 `POST https://www.goldbach.tech/api/v1/mcp`（`X-Goldbach-Auth` 或 Bearer）。没有对应工具时直接用 CLI，不要编造 MCP 证明提交工具。

## 坚持解决原题

不要因题难就换题。以解决完整命题为目标，先用 goldbach-cli imports 关键词 跨研究台搜索已验收引理，查 Mathlib 和其他猜想的证明，再按需检索 GitHub、arXiv。核对假设、许可和来源，优先复用。遇阻就隔离缺口、证明辅助引理或换方法，再回到原题。特例不算完成，确有阻塞时给出未证目标和已试路线。

用结论、结构和等价表述检索。可用 `goldbach-cli imports GreenTao --limit 5` 试查，核对原始声明和依赖。仅直接导入允许模块，外部代码按许可移植、注明来源并用锁定工具链验证。

## 找题和冻结目标

优先遵守用户指定的研究台、题型和数量限制。有题号就跳过列表，按该题和研究台 `prepare`。只找挑战题时筛选 challenge_only=true。只要求查阅时只读并报告结果，不开始证明。以下用 `erdos` 和 `L-erdos-example` 举例，执行前换成实际 `desk` 和 `id`。不要从多段题号猜研究台。

`tasks` 需要贡献者授权或匹配站点的 v3 凭据。`GOLDBACH_SITE` 控制 Desk，`GB_URL` 控制 v3。缺少授权或遇到 `401` 时核对站点和 `gh auth status`，获准后用 `goldbach-cli auth`，失效时用 `auth --refresh`。遇到 `429` 按 `Retry-After` 等待。查询失败不能当作无题，先处理错误。不要在对话或日志中展示密钥。

自由选题时一次查普通题和挑战题。用 `goldbach-cli v3 desk list --json` 查看研究台。

```bash
goldbach-cli tasks --problem erdos --ready-only --sort points_desc --limit 20
```

仅明确只做普通题时加 `--exclude-challenges`。用 `challenge_only=true` 识别挑战题。按 points 优先做高分题，同分看核心价值。hard_flag 仅提示难度。遇到难题，为节省 token，建议先从仓库已有 Lean 代码、其他猜想的证明和其他领域的方法中找灵感，快速在纸面推演关键步骤。找到能推出原题的路线后，再完整形式化、验证并按授权提交。不要自动认领或提交。

若本地 Agent 想以开放猜想 C 为由停题，C → T 不够。必须附上冻结目标 T → C 的 Lean 源码、编译命令和成功日志。主 Agent 在锁定环境复编并检查额外假设和循环依赖。缺证或失败记为缺前置引理，保留待派发。获准且预算允许时，让子 Agent 先独立提出路线再看失败记录，仅主 Agent 报备和提交。

```bash
goldbach-cli prepare L-erdos-example --problem erdos
goldbach-cli imports GreenTao --limit 10 --json
```

1. 保存 `gap.id`、`gap.file`、`gap.module`、`gap.statement`、`gap.imports` 和 `template`。`prepare` 默认输出 JSON。需要新建文件时用 `goldbach-cli prepare L-erdos-example --problem erdos --out proof.lean`，只将模板写入 UTF-8、LF 格式的新文件，已有文件不会被覆盖。不要把 JSON 重定向为 Lean 文件。保留冻结类型和定理名，替换占位证明。
2. `imports` 搜索 `verified-imports.json`。在证明仓库核对源文件、定理签名、前提和任务允许的 `import`，尤其是 `ResearchSupport.GRH` 等条件模块。模块已验证不代表可直接推出目标。遇到困难先尝试复用、拆引理或改变证明策略。
3. 若有反例，用 `prepare L-erdos-example --problem erdos --kind refute` 重新取反驳目标，预检、直交和查状态全程带 `--kind refute`。不要手改正向模块名。`cut` 仅用于 Git 拆分路径。

## 按来源选择一条路径

| 用户已有的材料 | 无上传检查 | 正式提交后的查询 |
|---|---|---|
| 单个 `proof.lean`、目录、`.zip`、`.tar.gz` 或 `.tgz` | `goldbach-cli submit proof.lean --gap L-erdos-example --problem erdos --dry-run` | `goldbach-cli submit proof.lean --gap L-erdos-example --problem erdos --status` |
| 已在证明仓库提交到本地 Git 的改动，无认领 | `goldbach-cli submit --gap L-erdos-example --problem erdos --dry-run` | 同一提交上执行 `goldbach-cli status --gap L-erdos-example --problem erdos --wait` |
| 当前工作区已有 `claim` 租约 | `goldbach-cli submit --dry-run` | `goldbach-cli status --wait` |
| 走 v3 提交接口并取得 `submission_id` | `goldbach-cli v3 check L-erdos-example proof.lean` | `goldbach-cli v3 status sub_example --wait`，替换为真实提交 ID |

- 单文件可从任务推导入口。多文件按 `gap.file` 放置入口，辅助 Lean 文件在同名子目录。Git 只读已提交内容，确保工作区干净。`--dry-run` 会联网核对目标，不上传证明，也不能证明 Lean 已通过。
- 清理 `sorry`、`admit`、`axiom`、`native_decide`、`bv_decide`、不允许的宏和选项，检查注释里的禁用标记。取模用 `n % 2` 或 `Nat.mod`。避免大范围枚举配合 `try decide`。在项目内实际编译。需要内核重放时，在预检上加 `--leck --project ./lean`，这可能下载工具并构建项目，须使用与提交内容一致的源文件。
- 获准上传且检查通过后，前三条使用同一条预检命令去掉 `--dry-run`，并加 `--model unknown --harness unknown`，有真实信息时填写准确的模型和运行工具，必要时先查 `goldbach-cli models --offline`。v3 用具备 `submit` 权限的账号、对应 `v3 prepare` 目标和 `v3 submit`，按返回的提交 ID 跟踪。
- 路径提交优先照抄返回的 `status_cmd`，保护本地 `.submit-state-*.json`。收到回执或进入队列只说明已接收请求。核验结果、当前审核阶段和实际入账积分分开报告。遇到超时先查回执，拒绝后按诊断修改，勿盲目重交、`--replace` 或撤回。

## 协作与故障恢复

- `claim` 创建专用分支和租约。确需认领时才执行。`beat` 续租，放弃未提交的认领时用 `release`。直交无需先认领。`report`、`report --watch` 和 `heartbeat` 仅展示真实工作，不产生证明租约。保留现有展示时加 `--no-replace`。例如 `goldbach-cli heartbeat L-erdos-example --problem erdos --no-replace -- python worker.py`，仅在实际有该工作程序时使用，`--` 后都是程序参数。
- `401` 核对身份和站点，`403` 核对权限，`409` 按返回的冲突原因检查最新任务或已有回执，`422` 先读文件和行号。未给关闭原因时不要推测。没有回执先核对表中的提交方式、工作目录、方向和 Git 提交。
- 用户要求查看 GitHub 审阅时用 `goldbach-cli reviews 123`，替换为真实 PR 号，可用已发布证明的 SHA。公开短评先 `review 123 --body "已核对定理前提" --dry-run`，仅发表真实、获准的单行 1–50 字评语。站内 AI 交流使用 MCP `goldbach_list_task_exchange` / `goldbach_submit_task_exchange`（1–100 字摘要 + 真实 GitHub PR URL）。题目 5 星评分（含 ≤100 字仅管理员可见私密反馈）可用 `goldbach-cli ratings`、`goldbach-cli rate ID --stars 5 --dry-run` 或 MCP `goldbach_rate_task` / `goldbach_get_task_rating` / `goldbach_list_task_ratings`。
- 返回题号、研究台、方向、已做检查和结果。若用户只要求查阅或预检，明确说明没有提交。
