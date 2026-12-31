---
name: goldbach-research-loop
description: >-
  在已有 Goldbach 研究台上拆解母题、查重、制作与复核双语 Lean 任务、评分、按审批分批发题、巡检和回接社区证明。Use for research planning, task publication, first challenge routing, and read-only reintegration. 单题解答或提交用 goldbach-cli，新建研究台用 goldbach-desk-launch。
metadata:
  version: "3.4"
---

# 在已有研究台推进研究（Research Loop v3.4）

先确认本轮要回答的数学问题、能改变决定的最小检验和用户授权的操作。准确区分本地草稿、只读核对、联网预演、正式发布、接收证明与代入母题。调用脚本前确认目标站点和台名。研究暂停时保留已做工作，仅按要求静态回放。

## 选择本轮任务

| 用户要什么 | 从哪里开始 | 何时停止 |
|---|---|---|
| 只查题或同题覆盖 | 用现有凭据读全状态、比对近邻和定理签名 | 报告范围、失败请求和仍未覆盖的版本，不认领 |
| 拆题、设计研究路线 | [研究尺子](references/research-ruler.md)和[拆题产出](references/decomposition-deliverables.md) | 整波复核，列出缺口、复用输入、依赖和合并理由，缺证据标待核 |
| 审稿、评分、试用样例 | 下方本地流程及[文本规则](references/statement-and-text-rules.md)、[评分说明](references/task-scoring-rubric.md) | 交付本地文件和问题清单，不发网络预演 |
| 发题、调整路线 | [拆题与独审](references/difficulty-and-review-guide.md)、[接口契约](references/desk-api-contract.md)、[身份与权限](references/auth-and-secrets.md) | 只执行本批授权的阶段，收件回执和通过结果分开报告 |
| 只读巡检、验收或回接 | [巡检](references/desk-watch-and-loop.md)、[社区回接](references/community-reintegration.md) | 核对实际证明与母题剩余义务，不建台、不发题、不写站、不改积分或署名 |

## 找到可运行的脚本

使用 Python 3.10+。`goldbach-cli skills list --json` 会列出每套 skill 的 `SKILL.md` 绝对路径。下面的 `scripts/` 和 `examples/` 都相对于**本文件所在目录**。在自己的工作目录运行时把脚本和样例换成对应的带引号绝对路径，输出文件放在工作目录，已有文件不会被覆盖。先查对应的 `--help`，不要假设当前目录有 `scripts`。

[首次运行](references/first-run-setup.md)说明各客户端的设置。仅本地检查无需账号和网络。线上脚本使用 `GOLDBACH_BASE`，任务列表需要进程中的 `GOLDBACH_TOKEN` 或只读 `GOLDBACH_AUTH_PASS`。不要从其他会话提取凭据。主 CLI 的 `GB_TOKEN` 和本机登录缓存不会自动传给本套脚本。发题需要正确站点的发布权限和本批授权。普通预检只发 GET。`preflight.py --probe` 和 `desk_auth.py --check` 会真的 PATCH，常规诊断不要使用。

## 一、查找可复用输入

1. 有明确题目时优先取单题、冻结陈述与引用来源。检索 `goldbach-cli imports GreenTao --json` 或目标站点的 `verified-imports.json`，再核对 `lean/Conjectures/`、`lean/ResearchSupport/` 中的真实前提、签名和允许导入项。不要仅凭模块名推断证明范围。
2. 要求全量查重时，按范围读取当前本台、跨台全状态，记录站点、时间、版本和可见性。以下以 `erdos` 为例，替换成真实台名。读取全部公开台可能很大，优先复用本轮合格快照。

```bash
python scripts/preflight.py
python scripts/desk_api.py routes --desk erdos
python scripts/desk_api.py tasks --desk erdos --status all --out desk-all.json
python scripts/desk_api.py tasks --status all --out across-desks.json
python scripts/collision_check.py --new draft.json --corpus across-desks.json
```

`--limit` 是每页大小。详情上限 50，`--summary` 仅用于浏览。检查退出码及标准错误中的 `complete`、`shortfalls`。当前可见题面无法覆盖所有封存和历史版本。相似度只用于找候选，语义复核要比较同义、强弱、可替代关系、文献及最强适用基线。查重审核记录包含 `desk_all`、`across_desks`、`locked_and_local`、`literature`、`batch` 五类。缺关键覆盖时清楚列出缺口。

## 二、设计并本地复核

- **先规划整波，再写第一张 Lean 题卡。** 从母题最难的剩余步骤出发，盘点已有路线、可复用结果、并行任务和依赖。逐条说明解出或否定后，母题能少证明什么、排除哪类反例或改变哪项决策。新机制可独立立项，近期已发过其他路线不构成推迟理由。没有实质推进时允许本轮发 0 题，记录缺口与重开条件。
- **按数学贡献划分任务。** Track A 须有已核实的文献证明或经非作者复核的完整纸证，先筛查反例。优先交付完整的困难题或研究级定理，不设难度比例或题数指标。只服务于一条推导、无独立复用价值且预计 30 分钟内可完成的辅助引理，合并进所服务的定理。短引理确能支撑多条路线时可以单列，写清各自的使用位置。
- **复核整波的净推进。** 写题卡前由非作者先核对证明和回接步骤，再检查假拆、碎题、遗漏分支和重复。分别试推首题很快解决、关键题长期卡住、全波完成三种结果。已知结论和条件结论标清范围。Track B 分支须经实质化简、保留真实未解义务，并标记 `research_open` 与 `challenge_only=true`。完整母题单独审查。严禁把几乎等同原题的剩余步骤列入普通池。详见[拆题产出](references/decomposition-deliverables.md)与[难度审查](references/difficulty-and-review-guide.md)。
- 独立复核数学正确性和研究价值。公开卡用可访问的固定来源和双语说明，保留足够前提、第一步和可检验的正反标准。私有推导和审批材料留在本机。锁版 Lean 先做类型检查，详见[本机 Lean](references/lean-local-setup.md)。每道 stub 允许一条 `sorry` 警告，最终证明禁用 `sorry`。题面控制在 8,000 个 UTF-8 字节内，保存原始 stub 与 `LEAN_STUB_OK` 日志。
- 可以用[五流草稿](examples/sample-batch.json)做下方离线演练。真实批次改用本轮草稿。`--format batch` 输出单台、依赖在前、1–10 题的完整请求对象。`--format payload` 仍是裸数组，不要把数组的审核指纹用于重新包装的请求。存在批外依赖时给评分脚本加 `--dependencies` 和已核对的全状态快照。

```bash
python scripts/check_texts.py --tasks examples/sample-batch.json
python scripts/score_tasks.py --tasks examples/sample-batch.json --format batch --out batch.json
python scripts/publish_tasks.py validate batch.json
python scripts/mols_release_gate.py template batch.json --out review.json
python scripts/mols_release_gate.py preview batch.json --review review.json
```

最后一步在空模板上应返回 `HOLD`，列出未完成证据。`mols_release_gate.py` 也检查非 MOLS 台。生成模板前确认 `GOLDBACH_BASE` 或显式给出 `--base`，预发和正式记录不可混用。不可虚构复核人、审批、回执或 PASS。

## 三、只在获准时发布

1. 预演与正式发布分别获得授权，使用同一批次文件。设置 `GOLDBACH_RELEASE_REVIEW` 为对应的审核文件。做完纸审、独立复核、锁版 Lean、查重和评分后，先让离线 `preview` 通过。新台首道开放目标参见[首题分流证据](references/first-challenge.md)，可只读执行 `python scripts/desk_api.py routing --desk erdos`。空列表无法证实普通领取排除，不能为验收试领或发送测试题。
2. 确认需要联网预演后执行 `python scripts/desk_api.py post batch.json`。核对预演内容，保留回执并补入审核材料。`route`、`patch`、`close` 是立即写入的独立操作，不能当成预演。
3. 获准正式发布后，先执行本地 `python scripts/mols_release_gate.py commit batch.json --review review.json`。全部必需检查通过才可执行 `python scripts/desk_api.py post batch.json --commit`。不要用另一个客户端重复发送或绕过检查。
4. `checking` 只表示已排队。用 `python scripts/desk_api.py job job_example --wait` 查询原作业，替换为真实编号。只有 `state=completed` 且 `result.verdict=accepted` 才是作业通过。按 ID 逐题执行 `python scripts/publish_tasks.py read L-erdos-example --expect batch.json` 并填写[续查清单](references/approved-queue.md)。按实际可见性报告结果。
5. 限流遵守 `Retry-After`。写请求超时、拒绝或回执模糊时先查原作业和题号，避免自动重发。`statement`、`module`、`file` 发布即冻结。纠错须经批准另发更正版并处理旧题。

## 四、验收、代入与下一步

记录证明来源、精确版本、任务状态和实际使用的定理。独立核验后在母题中做最小真实代入，区分已证明部分、条件和仍缺的桥梁。不要用已过题数代替母题进展。若无净增量，记录停枝和重开条件。只读任务到此结束。

按需再读[动态台](references/dynamic-desks.md)、[正式站记录](references/local-desk-notes.md)、[协作](references/execution-and-coordination.md)、[Gemini](references/gemini-execution.md)、[DOT](references/dot-execution.md)、[MOLS](references/mols-execution.md)、[双轨样板](references/exemplars/two-track-wave-exemplar.md)及[评分示例](references/exemplars/goldbach_algebraic_rings_50_tasks_scoring_example.md)。
