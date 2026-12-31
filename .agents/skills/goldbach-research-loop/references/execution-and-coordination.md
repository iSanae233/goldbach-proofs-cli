# Execution and coordination

Shared portable execution contract for `goldbach-research-loop` on any supported host (not a scheduler, proof of running workers, or publication authorization).

## 1. Host portability and roles

- Default: the agent receiving the Skill executes it directly with its host tools. DOT is not required. Load [dot-execution.md](dot-execution.md), [gemini-execution.md](gemini-execution.md), or [mols-execution.md](mols-execution.md) only for those specific hosts/runs.
- Bind problem, workspace, authorized actions, model/tool capabilities, team size, resource limits and stopping boundary from the current run's existing record (never create a parallel state store, spawn workers without authorization, or silently downgrade a requested model).
- A role is a responsibility, not automatically a separate process; however, sequential self-checking is never independent review. If a required independent reviewer is unavailable, keep that acceptance step pending while continuing other authorized work.

Under a small concurrency limit, reuse eligible identities in sequence. An author can finish before the two distinct nonauthors review the same frozen candidate. Count active assistants against the user’s limit, preserve blind work and authorship across groups, and keep a missing independent signature pending. Existing role names alone establish no independence.

## 2. Batch decision and team dispatch

Before starting a substantive research batch, record in the existing round/route note: exact parent obligation, strongest reusable baseline, unresolved interface, proposed discriminator, what each outcome changes, owner, budget and stopping condition. For community decompositions, have a non-author independently reconstruct actionable branches and complete the [wave planning check](decomposition-deliverables.md#社区开工与整波规划) before drafting the first statement.

When a team is explicitly configured, dispatch distinct responsibilities before integrating and track them in one compact table using actual IDs/receipts (never invented placeholders):

| Role / owner | Concrete question and parent consumer | Actual agent ID and dispatch receipt | Observed configuration | State | Deliverable or blocker |
|---|---|---|---|---|---|

- Completing an entire batch solo and listing configured workers as unused violates an explicit team instruction. Reuse suitable idle workers where available; preserve blind independent drafts before cross-reading when required.

## 3. Separate research from supporting work

- **Research outcomes**: new construction, genuine branch exclusion, useful bound, falsified mechanism, or bottleneck discriminator (a failed test can be real progress; a publishable task is not required every round). Prioritize paper proof + cheap scripts; do not treat writing full local Lean proofs as a prerequisite for research or task publication—leave Lean formalization to the community.
- **Supporting work**: certificate wiring, replay, input validation, memory/cache repair. Record exact consumer, owner, bounded budget and exit condition; at its boundary, return to route selection rather than chaining another maintenance pass automatically.
- Before starting another internal test or repair, check [what the community can already start](desk-watch-and-loop.md#社区还能做什么) and prepare independent publishable work within authorization.

## 4. Reporting discipline

Keep four outcomes separate: **(a) parent-obligation change**, **(b) exploration information**, **(c) supporting/formal verification**, and **(d) community/publication state**. Never certify a workflow fix from a document edit or apology alone—validate on the next actual batch receipt.

## 5. Evidence level discipline

Keep **numerical screening**, **conditional argument**, **exact certificate**, and **independently accepted proof** strictly separate. A small floating-point residual is planning/budget evidence, not an exact impossibility proof.

## 6. Continuation state and evidence contract

- Update the existing current record at resume, dispatch, worker wait, external wait, failure and stop with observation time, owner, active parent, exact pending action and receipt/blocker. Preserve superseded stops/resumes as history (do not let an old pause override a newer explicit user resumption).
- Distinguish four states: `RUNNING`, `WAITING_FOR_WORKER`, `WAITING_FOR_EXTERNAL_INPUT`, and `STOPPED`. A named dependency wait yields legitimately until its return event; a progress reply alone is not a stop.
- Distinguish a configured schedule, an enabled schedule, and a verified activation receipt. Validate any scheduler with an isolated read-only trial first. Do not assume `Same conversation` binds to a manual research chat.
- Keep one research owner and one publication writer per active package; a second executor reads receipts first and must not duplicate dispatch or overwrite live state. Reconcile stale records against actual jobs before takeover.
- Prefer the watcher's `reintegration_action` and inspect `pending_reintegration` (legacy `overall_action = NONE` must not hide pending returns; failed/stale polls never establish no change).
- A publication hold leaves authorized research available. Apply both the overall and per-desk [wave limits](desk-watch-and-loop.md) per activation. An explicitly lifted cap removes only that limit. Keep all reviews, resource limits, ownership and parent-refutation holds in force.

## 7. Decide what continues and what stops

Apply at worker return, package completion, real wake-up, and before yielding the coordinating turn (keep scope distinct: branch / supporting package / publication / entire run):

| Observed event | Required action | Scope / state |
|---|---|---|
| Worker returns evidence | Check claim & required review, update remaining obligation, compare routes, then dispatch next eligible step (or repair/pivot on failure). | Continue parent (`RUNNING` only while active) |
| Named worker still running & next step depends on it | Keep ID/receipt; do useful independent work if available, else yield to return event (never duplicate or invent completion). | `WAITING_FOR_WORKER` |
| Mechanism refuted in scope or repeats with zero info | Record exact exclusion/limit, stop branch; run bounded design/screen of a distinct mechanism and applicable external input. | Stop branch; reassess parent (not exhaustion) |
| Supporting package hits boundary/budget | Preserve result, return to route comparison before funding further maintenance. | End supporting package |
| Quiet watcher or no publishable task | Inspect `pending_reintegration`, [community availability](desk-watch-and-loop.md#社区还能做什么), distinct internal tests and due external discovery; hold gated writes. | Continue actionable work; quiet watcher ≠ idle |
| Any publication/proof/reuse/readback gate fails | Hold affected write, retain failure/draft, repair if authorized or pursue other eligible work. | Hold publication; stop run only if all work blocked |
| No actionable step after bounded design/discovery pass | Save exact missing input, reopen trigger, owner and real wake-up mechanism (if any). | `WAITING_FOR_EXTERNAL_INPUT` (no empty loop) |
| Required model, tool, resource or permission unavailable | Record exact blocker; continue feasible independent work if any, else save resume point (no silent model substitution). | `STOPPED` (scoped or full) |
| User stop, resource/round limit, or action exceeds authorization | Honor boundary, save completed/pending work and receipts; do not auto-resume via old schedule. | `STOPPED` |
| All original parent obligations & composition pass independent final review (or valid parent counterexample accepted) | Record accepted full result and remaining admin tasks separately. | `STOPPED` (`PARENT_ACCEPTED`) |

When the host can execute the next authorized step in the current turn, execute it instead of ending with a progress summary. If no scheduler exists, save a clean resume point and never claim background execution.
