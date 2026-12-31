# MOLS 十阶执行检查（本地）

这里是已批准队列及现有巡检状态的操作说明，不是新状态系统，也不是平台开关。所有公开调用仍按最新授权；离线检查没有网络、不会预演或提交。判断人须亲自看数学证据；校验器不证明数学、不查重搜索、不验证署名身份，不能用生成模板代签。

## 0. 本地运行绑定与协调入口

本文件只适用于当前本机十阶 MOLS 运行，不是分享 Skill 的默认配置。通用执行规则见[执行与协调](execution-and-coordination.md)；只有用户选用 DOT 才加载 [DOT 适配](dot-execution.md)。席位数、模型和当地路径以该运行 WORKFLOW 的最新用户配置为准，不写成通用要求。

R22–R23 的证书接口及数据接线保留为辅助成果，原轮号与证据不改、不补造六席调用。下一正式轮按当前团队配置先留真实派工回执；根负责取舍与整合，辅助维护有承接者、预算和退出点，包结束后回到路线比较。`mols_workflow.py dispatch` 只检查记录和范围，不核实 Agent 活动、模型或投入价值；返回通过不替代真实派工、独审或研究进展。不能因本地检查可跑，就让根独作持续替代已要求的团队研究。

## 1. 派工和汇报前

在既有轮报/派工页旁保存同一记录的 JSON 视图，用脚本校验；独立盲稿可先写，无需先证明自己创新。

- 顶层为 mode、parent_obligation、strong_baseline、baseline_version、old_tool_reuse、new_mechanism、baseline_relation、smallest_test、positive_action、negative_action、budget、stop、reviewer、scope。范围对象包含 object、version、mapping（真实解与简化模型的映射方向）、evidence_scope、claim_scope、outcome 及相应断言。四档标识是 fixed_sample / relaxation / complete_branch / mother_problem。
- 检查时用 py -3 -X utf8 scripts/mols_workflow.py dispatch PATH 或 scope PATH。旧条件蕴含新条件用 old_implies_new 且 math_delta:0，返回 REUSE_STOP；独立的证书长度、形式接口或计算收益用 other_value 及 value_test，不记净排除。关系不明时只给 SMALL_DISCRIMINATOR_ONLY，不放大采样。scope 脚本挡越级、把 UNKNOWN/TIMEOUT 当排除、把松弛可行当原问题可行；整支排除还要 coverage_complete:true 和实际覆盖证据。ALGORITHM 的通过不代替非作者实际核查。

## 2. 用实际发布客户端，而不是绕开它

最近 MOLS 五题的历史 wrapper 直接用 publish_tasks.py 的 Client.request；受支持的 desk_api.py post 现在也走同一门禁，短路在只读 /api/v1/whoami 凭据检查与任务 HTTP 请求前（普通预演与发布不再执行 PATCH 探测）。历史 root 包装脚本及回执是原始证据，不再作为新发题入口（它们可能先写本地 commit-sent 标记）；直接走已批准清单及 desk_api.py。其他题台复用[通用发布检查](difficulty-and-review-guide.md#43-发布)，无需引入本机 MOLS 运行配置。不要用裸 HTTP 绕过本地门禁。

1. 冻结真正将发送的 JSON，按题或可独立请求的依赖组保存。运行 py -3 -X utf8 scripts/mols_release_gate.py template PAYLOAD，把输出保存于同批 approved-queue 旁为 release-review.json，初始全 UNKNOWN，仅填真实证据。持久引用原审阅页、批准记录和原始回执，不另开同内容的放行表。
2. 每题总记录绑定完整任务规范化 JSON 的 SHA-256 和题面 UTF-8 字节 SHA-256；每门的 fingerprint 只绑定它实际依赖的输入。修改后先比较新模板，保留没有变的门与原时点，只重查受影响的门。任务级封套、授权及预演须重绑，不把文件行尾或键顺序变动误当题面变化。保留 RFC 3339 UTC 实核时间、真实作者/核查人、判语和每份证据的路径及原字节 SHA。独审和查重价值复核须由两名不同的非作者签认。
   **独立发题的依据。** 在每题原有的 `gates.independent_review.granularity` 中记录以下四项。判断和整波规划表保存在本地，沿用该门的非作者、时间及带 SHA-256 的 `evidence`，不得放进公开题面。

   - `parent_effect` 写明结果或反例会消除哪项母题义务、保留哪些条件，或改变哪项研究决定。
   - `why_separate` 写明并入相邻题会失去哪项独立工作。若保留短引理，指出实际使用它的不同路线和位置。可参考[整波规划](decomposition-deliverables.md#社区开工与整波规划)。
   - `wave_sha256` 填整波规划表的文件摘要。将这份表作为 `dedupe.evidence` 的附件，在 `dedupe.dedupe.sources` 中 `source=batch` 的 `evidence_sha256` 列表里引用同一摘要。分多次发送时，各请求都引用同一份当前规划表。增删候选要更新该表，重审受影响的独立价值和查重记录。程序核对本次附件的字节及两位复核者引用的一致性，无法发现未登记的其他请求。
   - `decision` 初始为 `UNKNOWN`。仅在独审确认可单列且上述三项已核实时填 `KEEP`。应合并时记录 `MERGE`，修改草稿再送审。缺项、未决或应合并都会阻止预演和提交。程序只检查记录完整性，数学判断由复核者负责。

   **旧审核记录。** 保留原件，在新文件生成模板。补做缺失的粒度判断。同一请求内增删题或更改其他题的目标、导入、依赖、来源、双语题面或说明等会改变独审和查重指纹。重新核对受影响的门，无需重复完成仍有效的 Lean 检查。分批提交时仍须在附件中覆盖整波，不得靠分批跳过比较。

3. dedupe 门填写 detail 字段 dedupe：remaining_work、judgment、nearby（reference、relation、comparison、disposition）及 sources。必有 desk_all、across_desks（两者全态、pre_release、本地核验策略 24 小时内）、locked_and_local、literature、batch。每项填写 scope、version、checked_at、expected、actual、pagination_complete、outcome、evidence_sha256、failed_requests。保留真正失败请求；补齐须举同请求重试证据，写 RETRIED_COMPLETE 与 recovery_evidence（已绑定的 SHA）；补充来源失败如无碍需有 nonimpact_reason。零命中不自动证明数学不重复；必查缺口不能删成补充。
4. scope 门引用同结构的结果范围记录。lean 门绑定 toolchain、dependency_revision、stub_sha256、exit_code 和 extracted_statement_sha256。按[题面模板](statement-and-text-rules.md)逐字节核对题号对应的完整目标，保留原始换行。texts_score 门用 text_score 填 hard_errors、points_base、band、rubric_revision，保留五档与双语人工复核。authorization 记录批准来源 reference 与 actions（preview/commit），不会向站点授权。Track A 的 track_a_proof 签认完整证明依据。Track B 的 track_b_open 签认仍开放、目标紧致化和正反交付，不要求证出。独立的 track_b_routing 必须核同台动态入口、默认推荐/常规领题排除及主动研究选领。
5. 离线先跑 py -3 -X utf8 scripts/mols_release_gate.py preview PAYLOAD --review REVIEW。全部合格且当前授权明确才能使用正常的预演，预演不保证只读。写回 preview 门的 request_sha256 和原始已验收回执（同步须按复核指南 §4.4 逐项比对全部已发送字段及题面哈希；异步必须保留同 job 的 intake、终态，回执能证明是 dry-run 且终态逐题可绑定；仅 checking 或公开终态不带足够字段就保持 UNKNOWN，不重投）。先跑离线 commit，再设置 GOLDBACH_RELEASE_REVIEW 为该记录路径，才按现有步骤提交并逐字段回读。一次 HTTP 包内有一题被阻断则不发该包；互不依赖的合格题在单独、重新绑定并正确预演的小包可继续。查是否反复有 in-flight job 的原已批准清单要求仍有效。

## 3. 单题回接、恢复与计功

- 观察状态由 watch_desks.py 保留在现有 watch-state.json。全态分页须完整；429、缺页、重复 ID 或总数变动不推进观察基线。发现 proved/refuted 或其冻结版本的实际证据变更，记录 pending，不等 P2，也不凭平台裁决替代独审。保持原里程碑另作提示。单文件 watch-state 更新受文件锁和替换保护；报告、历史和状态不是一起原子提交，失败看退出码和最新记录。轮询过程中别人改了状态，前者报错退出，须重新读，不覆盖回接。
- 用 py -3 -X utf8 scripts/watch_desks.py --config CONFIG --pending 读已有未完成项（无网络）。社区直送局部证明或卡点也可以用 --reintegrate OP_FILE；本地操作 JSON 为 {"desk":"mols-ten","action":"register","evidence":{...}}，包含 task_id、statement_sha256、kind（proof/refutation/partial/blocker）、canonical_submission_id 或 evidence_sha256、source；缺稳定证明标识先 pending，后续归并而非记功。对已知历史结果首次补入巡检状态时要诚实引用历史原来的时点，不覆写旧回执。
- 用同命令提交本地 transition：顶层 desk、action:"transition"、key、update。update 记录 status、reviewer、checked_at、record（相对 watch-config 目录的既有审阅页或绝对路径）及 record_sha256。阶段核验还须 contributor、verification_stage、evidence_sha256、scope。先 verified，再在母题实际代入后填 reintegrated；附 parent_version、obligation、substitution、remaining、already_covered 和 covered（稳定的数学义务/覆盖单元 ID，不是重复渠道或独立跑次）。程序扣掉旧覆盖以及同义务已经记过的单元；数学上何为等价单元由非作者判断。同一版本恢复可重送同一终态而不会重复计功。中断留 pending 或 verifying，后续同一个 key 续查。异源独立证据不自动认为新增。同一份退出/终态如需更正，保存更正证据，不删历史。
- 本地判断不触发平台写入、领奖、自动开工或发布。当前直接只读巡检也应按本接口登记有价值回流；若该项目尚无 watch-config，不为维护扩大部署；先在现有社区台账接续，不冒称自动调度已切换。

## 4. 本次 Track B 的状态

公开契约的源码展示有独立挑战标志及不同推荐、自动/shortlist、指定 ID 路径；ready_only 主要是依赖就绪，不等价于自动领取。2026-12-14 23:50 UTC 只读全态返回 96/96（84 proved、12 open）；12 个开放 target 均 challenge_only=false。此前同台默认与 include_challenges 两次只读均是同 12 项；另一题台的 seed/部分请求不能证明 MOLS 动态创建行为。当前 Track B 是 UNKNOWN，而不是已分流、也不是断言站点一定做不到。需要同版本动态正控与正式公开契约或同等部署证据，显示新动态 B 合法设置、回读并隔离默认候选和常规领题，研究入口能主动选；不拿试发、试领或改旧题来补证。合格 A 和原授权内的内部研究不受此 B 缺口阻断。
