# Gemini / Antigravity continuation adapter

Load only for a Gemini run in a host that provides these capabilities. Follow the shared [execution contract](execution-and-coordination.md); model names, concurrency and local paths come from the authorized run, not this portable adapter.

## Recover before dispatch

Read the existing current record, recent owner/worker events and actual artifact receipts. A visible `Waiting for subagent` is a dependency wait, not proof of inactivity. A visible reply is not proof of permanent stopping. Reconcile old pause records against newer user instructions before acting.

If a manual research conversation is active, do not start a competing copy from a scheduled conversation. Preserve its owner and pending work. Use isolated read-only observations until its handoff is evidenced. A stale heartbeat alone does not grant takeover; inspect the actual pending job/receipt and record the resolution.

## Bind the actual automation

- Use supported host tools, or the visible task editor when no suitable connector exists. Do not invent a CLI or edit private host databases.
- Reuse the existing task where possible. Read back enabled state, cadence, exact model/effort, execution machine and conversation mode. A lightweight poller must not silently become the mathematical author/reviewer; research uses the user-selected model and team configuration.
- Inspect the meaning of `Same conversation each run`. In the inspected host it resumes the automation's latest unarchived conversation, or creates one if absent; it does not select the original manual research chat. Carry the current run pointer and ownership in the saved instructions.
- `No runs yet`, a paused toggle or an unexecuted cron declaration is not operational acceptance. Activation requires existing user authorization; an actual host-only manual step remains a concrete blocker, not a generic approval ritual.

## Handle each activation

1. Honor a newer user stop or resource limit. Read current ownership and reconcile completion/failure receipts before taking work.
2. Poll once with the canonical watcher. Check exit status and the report's fresh timestamp. A failed request must not advance the baseline or be reported as no change; preserve its real error and pending work.
3. Prefer `reintegration_action` over legacy `overall_action`, and inspect `pending_reintegration`. Handle P0 scope/evidence, P1/P2 and useful individual results through the read-only [community reintegration mode](community-reintegration.md). A legacy `NONE` with pending items is not idle.
4. Compare remaining obligations with a distinct internal mechanism and due external discovery. Record the exact next action and owner, then actually dispatch within the authorized configuration. If none is actionable after the bounded design pass, record an external-wait condition and the real next wake-up.
5. Enforce the configured overall and per-desk [wave limits](desk-watch-and-loop.md) for each activation without discarding unfinished research. Every publication retains the original proof, reuse, difficulty, authorization and readback gates. A UI model setting or a self-review does not substitute for independent review.
6. Update the same current record on every transition. Separate running/waiting/stopped state from scheduler enabled state, proof status and publication status.

## Acceptance

Run one isolated, read-only activation before relying on recurrence. Record the host run receipt, actual executor/model, command exit status, report timestamp, pending-action selection and absence of publication. Test the old compatibility case (`overall_action=NONE`, `reintegration_action=REVIEW_PENDING_RESULTS`) explicitly. Keep trial outputs outside the live watch directory. Then read back the normal saved instructions and next scheduled run. Report what this test demonstrates; future mathematical work and publication still require their own evidence.
