# Initial base-score (`points_base`) rubric and empirical benchmarks

## AIForMath 使用说明（四档难度、五档起评分）

前置的社区回收、三问防 99+1、全局续投判断、外部发现与四源查重门禁以 [拆题产出规范](decomposition-deliverables.md) 与 [复核指南 §3.2](difficulty-and-review-guide.md#32-逐题语义查重与复用) 为准；**只有先复用/合并旧节点、再对实际新增任务评分**。分数不替代数学价值、非作者复核或发布授权；百分制研究价值、初始分 `points_base`、动态实时分 `points`、平台积分结算与主攻净推进各自独立记账。

### 双轨与评分映射

| 轨道 | 角色与状态 | 起评分分档 |
|---|---|---|
| A：可证推进线 | `role: lemma / endpoint / conditional`（死题数 = 0） | `mathlib_provable`（`simple` / `medium` / `hard`）；研究级已知定理沿用 `literature_theorem` 枚举（自主纸证在依据栏写明），计入 `research_theorem` |
| B：前线开放目标 | `role: target` + `tier: research` + `status_kind: open_conjecture` | `research_open`（60–150），独立分表统计（仅评分器分档，非新展示难度或 `role`） |

- `conditional` 只按显式蕴含式自身工作评分，不把开放前提的难度混入。A 不能因 Lean 未完成就改标 `open_conjecture` 抬分；B 的有限试算不能改标为已知定理。
- Q0 与同层箭头警报（同时识别 Unicode 与 ASCII 简写）阻断两轨（开放性本身不是 Q0）；人工编码不可覆写警报。省略 Q 保守取 Q1，省略 V 取 V0（V1 须有真实证明方案或验算证据）；缺 Lean 的规划页只给暂评分。非有限浮点值与不一致的 `(tier, status_kind)` 搭配会阻止生成发布数据；`status_kind` 是数学状态，不等于平台 `open/proved/refuted/closed`。
- **依赖图 G**：共享节点只计一次，剔除复用/重复题后在真实批次依赖图上重算 G（不因 A/B 分表切断依赖，跨批已证依赖另留引用，不重发旧题抬高 G）。历史 `rubric_codes.G` 仍能读取，计算时一律忽略。
- **工具链与边界**：`1–150` 为本项目建议区间（正式站策略上限与可变字段以 [正式站策略](https://www.goldbach.tech/api/v1/policy) 与 [动态研究台](dynamic-desks.md) 为准）。输入支持单条/数组/`{"tasks": [...]}`（旧称 `frontier_theorem` 按 `literature_theorem`）；运行 `python scripts/score_tasks.py --tasks prepared.json --format report`（另存 `json`/`md`），退出码 `0` 通过、`1` 为 Q0/可疑语法、`2` 为输入无效，勿合并 stderr 到 JSON。正式复核使用 `--format batch --out batch.json` 生成带台名的请求对象。`--format payload` 用于需要裸数组的旧工具。两者的审核指纹不可混用。只导出公开字段，保留接口业务 `track`，滤除本地 `A/B`、证明依据和审核路径。自动补一对难度前缀，拒绝重复或错档。角色与分档冲突、批内循环、把 B 列作前提或题面超过 8,000 字节均不能导出。导出必须显式给出 `role`、`tier` 和 `status_kind`。历史草稿仍可只读估分。
- **分流与粒度**。两种发布格式都要求 `role=target` 显式指定布尔值 `challenge_only=true`。同台同批的 Lean 题面字节、导入顺序和前置题集合完全相同，即使更换题号也不能重复导出。保留一个目标并重接依赖，再重新评分。
- **近邻复核**。`collision_check.py` 同时比较现有语料与本轮候选，并逐对比较候选。退出码 1 提示有同号或达到阈值的近邻，2 表示输入错误。高相似度只提示人工审查，判断同一机制能否合并，低相似度也不免除整波复核。在[独审记录](mols-execution.md#2-用实际发布客户端而不是绕开它)中写清独立价值。
- **跨批依赖**。若 `depends_on` 引用批外题，导出时加 `--dependencies ALL.json`，复用 `desk_api.py tasks --status all` 的题号索引。依赖行须含匹配的 `id`、`status=proved` 和 `statement_sha256`，有题面时还核对原字节。每次实际发送按该请求的题目集合重新判断批外输入。把同一快照放进查重门已有的 `evidence`，将该文件 SHA-256 填入 `gates.dedupe.dedupe.dependency_snapshot_sha256`。这项检查只读本地快照，仍需核实来源、覆盖、时效和适用性。
- [五流离线示例](../examples/sample-batch.json)摘自历史规格，保留原题号和命题。可在 Skill 目录用 `python scripts/score_tasks.py --tasks examples/sample-batch.json --format report` 或换成 `payload` 试算。两题单独组成样本，图分不代表原整波分。样本未附验收与授权，禁止重新发布。
- **50 题校准样例勘误**：[50 题原始样例](exemplars/goldbach_algebraic_rings_50_tasks_scoring_example.md) 算术复算总计 3768（专题小计 641/1058/772/712/585），排序后第 25、26 个为 96、98，全批中位数应为 **97**（原文 101 有误，原件保留）。

This reference defines the deterministic `1–150` integer initial-score
(`points_base`) rubric used by `scripts/score_tasks.py`, calibrated against
9,350 tasks across all four statuses (`open`, `proved`, `refuted`, `closed`) on
the live research desk.

The desk measurements below are historical calibration evidence, not a fresh
status query. Reuse the formula, not an assumption that the quoted population,
accrual policy or open-task counts are current.

## 1. Live desk accrual law and time-accrual harmony

Across 1,475 `proved` tasks with `points > points_base` and integer Unix
timestamps (`opened_at`, `updated_at`), live score accrual obeys

```text
points(t) = points_base + floor(elapsed_open_seconds / 180)
```

- **Accrual rate**: empirical median `181.70 s / point` (interquartile range
  `180.40 s – 184.68 s`), i.e. **1 point every 3 minutes** (`+20 points/hour =
  +480 points/day`) while `status == "open"`.
- **Resolution freeze**: accrual stops permanently once a task transitions to
  `proved`, `refuted`, or `closed`.
- **Harmonising day-0 difficulty with veteran open tasks**: `9,270 / 9,350`
  historical tasks (`99.14%`) were uploaded with `points_base = 1`. Leaving
  every tier at `1` under-rewards hard lemmas and deep theorems solved shortly
  after publication, whereas setting initial scores too high would leapfrog
  open conjectures that have genuinely resisted attack for days (`open`
  research-level tasks sit at `P10 = 227`, `median = 291`, up to `3,016`).
  Anchoring `points_base` on the `1–150` integer scale (`0–7.5` hours of open
  accrual equivalent) establishes immediate day-0 tier separation aligned with
  historical `proved` medians (`7 / 8 / 16 / 34`) without displacing multi-day
  open problems.

### Empirical desk quantiles vs `1–150` sub-tier bands

| Tier | Status slice | Count | P10 | P25 | Median | P75 | P90 | Calibrated `points_base` band |
|---|---|---:|---:|---:|---:|---:|---:|---|
| `simple` | `proved` | 251 | 2 | 4.0 | 7.0 | 9.0 | 11 | **`1–2`** (`0–3 min` lead; matches historical `1`-point baseline) |
| `medium` | `proved` | 367 | 1 | 4.0 | 8.0 | 16.0 | 25 | **`2–8`** (`3–21 min` lead; reaches historical `proved` median `8`) |
| `hard` | `proved` | 237 | 1 | 7.0 | 16.0 | 29.0 | 57 | **`8–24`** (`0.4–1.2 hr` lead; spans `P25 = 7` through `median = 16` toward `P75 = 29`) |
| `research` | `proved` | 127 | 7 | 14.0 | 34.0 | 79.0 | 221 | **`26–65`** for `research_theorem` (`1.3–3.25 hr` lead; brackets `median = 34` to `P75 = 79`) |
| `research` | `open` | 157 | 227 | 291.0 | 291.0 | 345.0 | 1397 | **`60–150`** for `research_open` (`3–7.5 hr` lead; sits cleanly below multi-day `open` `P10 = 227`) |

## 2. Exact-span five-component integer formula

Classify each task into one of five sub-tiers (`simple`, `medium`, `hard`,
`research_theorem`, `research_open`), noting that `[Difficulty: research-level]`
splits into known theorems backed by checked literature or independently
reviewed complete paper proofs (`research_theorem`) versus admitted unsolved
frontier targets (`research_open`). Known mathematical truth does not imply
that a Lean proof has already been accepted:

```text
raw_score   = B_tier + M_machinery + Q_rigidity + G_role + V_verif
points_base = clamp(round(raw_score * R_penalty), band_min, band_max)
```

Every sub-tier uses non-negative integer weights satisfying `B_tier = band_min`
and `B_tier + max(M + Q + G + V) = band_max`, so any defect-free task
(`R_penalty = 1.0`) lands directly on an exact integer inside its band with
zero ceiling clamping:

| Sub-tier | Difficulty tag | Status kind | Band | Base `B` | `M0 / M1 / M2 / M3 / M4` | `Q1 / Q2` | `G0 / G1 / G2` | `V0 / V1` |
|---|---|---|---:|---:|---|---|---|---|
| **T1** | `simple` | `mathlib_provable` | `1–2` | `1` | `0 / 0 / +1 / - / -` | `0 / 0` | `0 / 0 / 0` | `0 / 0` |
| **T2** | `medium` | `mathlib_provable` | `2–8` | `2` | `0 / +1 / +2 / - / -` | `0 / +1` | `0 / +1 / +2` | `0 / +1` |
| **T3** | `hard` | `mathlib_provable` | `8–24` | `8` | `0 / +3 / +7 / +10 / -` | `0 / +3` | `0 / +1 / +2` | `0 / +1` |
| **T4A** | `research` | `literature_theorem` | `26–65` | `26` | `0 / +7 / +15 / +24 / -` | `0 / +6` | `0 / +3 / +6` | `0 / +3` |
| **T4B** | `research` | `open_conjecture` | `60–150` | `60` | `0 / +10 / +22 / +38 / +58` | `0 / +14` | `0 / +6 / +12` | `0 / +6` |

## 3. Component criteria

### Proof machinery gap (`M0..M4`)

- **`M0` (Direct automation)**: closed by `decide`, `omega`, `norm_num`, `ring`,
  or one existing Mathlib lemma on bounded integers.
- **`M1` (Elementary multi-step)**: finite case splits, `ZMod` parity or
  congruence chains, explicit quadratic norm arithmetic, or `2 x 2` triangular
  matrix determinant checks.
- **`M2` (Substantial Mathlib infrastructure)**: ring/polynomial structure
  unfolding on `simple` tasks, or multi-lemma algebraic theory building on
  higher tiers: universal `AddCommGroup` invariants, non-UFD prime-element
  divisibility, arbitrary odd-dimension matrix determinant congruences, or
  `Polynomial` / `MvPolynomial` primitiveness and total-degree elimination.
- **`M3` (Deep theory or missing analytic/algebraic bridge)**: recursive Hensel
  `PowerSeries` coefficient lifting, irrational radical (`Real.rpow`) cubic
  norm-sign equivalences, Smith normal form combined with Dirichlet primes in
  arithmetic progressions, number-field circle-method / narrow-class-group
  machinery, or 8-variable quadratic-form positive-orthant representations.
- **`M4` (Flagship open barrier, `research_open` only)**: strictly implies
  binary Goldbach, implies Landau-Bunyakovsky prime values of degree `>= 2`
  polynomials (such as `m^2 + m + 1` or `x^2 + x + 41`), or asserts a
  threshold-free global additive prime law across an entire ring, plane, or
  positive orthant.

These are scoring descriptors, not admission permissions. M4 is available only
after the target passes the compact-frontier and branch-advancement gates; an
unchanged parent or an irrelevant peripheral package still fails those gates.

### Quantifier rigidity and safety penalty (`Q2 / Q1 / Q0` and `R_penalty`)

- **`Q2` (Sharp / locked quantifiers, `R_penalty = 1.0`)**: bidirectional `↔`
  characterisation, or an exact numerical threshold backed by an explicit
  obstruction immediately below the cutoff, with all summands locked inside the
  intended positive cone/quadrant/octant and immune to rational `Dirichlet GRT`
  shortcuts.
- **`Q1` (Asymptotic / unspecified threshold, `R_penalty = 1.0`)**: uses an
  existential threshold (`∃ N : ℕ, ∀ z, N ≤ norm z → ...`) without trivial
  bypasses.
- **`Q0` (Defective / bypassable quantifiers, `R_penalty = 0.5` + hard flag)**:
  triggered if any of three defects occurs:
  1. Top-level implication `P → Q` has a rational analytic consequent `Q`
     already provable under the desk's `uses_grh: true` (`Dirichlet GRT` for
     Riemann `ζ` and rational Dirichlet `L(s, χ)`), allowing a solver to ignore
     `P`.
  2. Summands omit positive-cone/quadrant/octant constraints where signed
     cancellation collapses the claim to a classical four-square or trivial
     identity.
  3. Top-level `→` (precedence 25) and `↔` (precedence 20) appear
     unparenthesised in the same scope.
  Fix `Q0` statements before publication rather than shipping a discounted
  defective task.

### Dependency graph role (`G0..G2`)

- **`G0` (Standalone node)**: `in_degree == 0` and `out_degree == 0` within the
  batch.
- **`G1` (Single-link bridge or synthesis)**: `in_degree + out_degree == 1` and
  topological depth `<= 1`.
- **`G2` (Multi-branch hub or deep synthesis)**: `in_degree + out_degree >= 2`
  or topological depth `>= 2`.

### Local verification depth (`V0..V1`)

- **`V1` (Verified grid or constructive route)**: `brief` documents an explicit
  Mathlib proof route, exact finite lattice rank computation, or exhaustive
  local counterexample sweep.
- **`V0` (Citation or asymptotic heuristic only)**: relies on literature
  citation or asymptotic main-term heuristics without a local grid sweep.

For B, V1 describes only the verified computation or reduction within its
recorded scope; it is not a proof of the open target. Keep positive, negative
and stuck-outcome criteria and already failed shortcuts in the target card.
For either track, a claimed check without execution evidence earns no V1.

## 4. Worked calibration anchors

- **`simple` (`1–2`)**: `L-goldbach-quaternion-normsq-parity` (`M0` -> `1`),
  `L-goldbach-r20-zmod-unit-pair-count-two` (`M1` -> `1`),
  `L-goldbach-zsqrt2-split-prime-not-prime` (`M2` on `Zsqrtd 2` -> `2`).
- **`medium` (`2–8`)**: anchor-5 finite interval check (`5`), anchor-13
  non-adjacent gap witness (`6`), Heegner `d = -19` corner counterexample
  `2 + 5ω` or `ℤ[X]` positive-coefficient obstruction `2X² + 3X + 2` (`7`).
- **`hard` (`8–24`)**: modular and positive-octant corner obstructions
  (`16–17`), odd-dimension matrix Goldbach equivalence and non-UFD
  prime-element / universal `AddCommGroup` invariants (`19–21`), formal
  power-series Hensel characterisation and cubic `rpow` norm-sign equivalence
  (`22–24`).
- **`research_theorem` (`26–65`)**: multivariate `ℤ[X₁,…,X_k]` equal-degree
  irreducible split (`50`), Qin–Bloy even-dimension prime-determinant matrix
  theorem (`56`), Goldbach-ring / Lemoine universal relation-lattice
  classifications (`62`).
- **`research_open` (`60–150`)**: asymptotic real-quadratic / Octavian /
  positive-definite matrix cone conjectures (`94–110`), sharp-cutoff non-UFD /
  polynomial / cubic positive-octant conjectures (`102–130`), and flagship
  binary Goldbach / Landau–Bunyakovsky equivalent conjectures (`138–144`).
