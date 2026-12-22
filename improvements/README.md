# Agent Bridge improvement backlog

Running log of findings from Agent Bridge sessions. Add new findings here with evidence, a suggested change, and a way to verify it. Keep confirmed bugs separate from proposals. Logging an item does not authorize implementation.

**Status:** AB-001, AB-002 and AB-004 are fixed. Local index changes remain visible; they are not attributed to the agent without evidence. AB-005 is partially implemented: the TUI plan-approval dialog defaults to one exchange and requires confirmation for an unlimited run. Detached approvals and decisions preserve an explicit exchange limit. Milestone checkpoints remain open; per-role estimates are shown by `agent-bridge usage` (UI: `u`). AB-008 and AB-011 are fixed. AB-007 is partially implemented: a quiet turn alerts the owner after `[notify] quiet_after`, the dashboard and `status` show the quiet time without counting heartbeats, and opencode subagent tool calls count as activity; a pause/recovery policy and provider-retry detection in the display remain open. All other items below remain open.

## AB-001: Show interviews and plan approvals in the OWNER panel

**Confirmed UI bug.** During the ALM interview, the dashboard said `NEEDS ANSWERS` and offered `i`, while the OWNER panel said `nothing waits for you`. The panel counts decisions, blocked items, and plan changes, but does not check `INTERVIEW` or `PLAN_REVIEW`.

**Suggested change:** Have the OWNER panel and next-step banner use the same owner-action logic. Show the pending question count and `i` during an interview, and `v` to read and `a` to approve during plan review. Reserve the empty-state message for when no owner action is pending.

**Verify:** Cover both phases and a genuine idle state in TUI tests. Relevant code: [owner card](../src/agent_bridge/tui/draw.py) and [next-step logic](../src/agent_bridge/tui/model.py).

## AB-002: Separate repo changes from observed agent writes

**Confirmed misleading alert.** ALM logged `PLANNER TURN CHANGED THE REPO`; the only path listed was `.codegraph`. The tripwire compares before-and-after snapshots. That establishes timing, not who wrote the path. Observed write-tool calls already have a separate alert.

**Suggested change:** Say `Repo changed during planner turn` (or the corresponding role), show the changed paths in the alert details, and keep observed write-tool use separate. Consider a configurable downgrade for known local index artifacts without hiding changes to source or contract files.

**Verify:** A background-only `.codegraph` change does not imply an agent write; an observed write-tool call still produces its own warning. Relevant code: [turn tripwire](../src/agent_bridge/engine.py).

## AB-003: Show and enforce the scope of plan approval

**Proposal prompted by ALM.** The draft said discovery was already approved while Bridge was still in `PLAN_REVIEW`. The TUI's `Approve and build` label also sounds broader than the draft's discovery-only kickoff. No out-of-scope work was observed.

**Suggested change:** Use prospective language in drafts (for example, `This approval authorizes discovery only`). Show exactly what the action approves and whether it starts the worker; retain `Approve only` for recording approval without execution. Support explicit owner approval gates between phases so completing discovery does not automatically start implementation, and implementation approval does not authorize production cutover.

**Verify:** A discovery-only approval permits discovery but leaves implementation blocked across restart until the owner explicitly approves it. The approval dialog and ledger show the scope, and `Approve only` starts no worker. Relevant code: [approval dialog](../src/agent_bridge/tui/app.py) and [plan approval](../src/agent_bridge/planner.py).

## AB-004: Do not count successful approvals as warnings

**Confirmed reporting bug.** In ALM, `agent-bridge status` showed `warnings: 1 since the last launch`, and the sole entry was `CONTRACT APPROVED (owner)`. Status counts review-log entries by time without distinguishing a routine approval from a warning.

**Suggested change:** Classify review events by severity before counting or displaying warnings in status, the TUI, and reports. Keep routine approvals visible in the audit log.

**Verify:** With only a contract approval after launch, status reports zero warnings and the review log still shows the approval. With a genuine repo-change alert in the same run, status reports one warning. Relevant code: [status summary](../src/agent_bridge/cli.py) and [review entry parsing](../src/agent_bridge/report.py).

## AB-005: Make bounded runs the default and measure progress against milestones

**Observed in ALM.** Approve and build launched an unbounded discovery run. After 125 exchanges, Bridge had logged 256 turns and $109.96 at API prices, with no Rust implementation or completed runtime walkthrough. All 125 builder reports registered a repo change, so the unchanged-exchange counter did not detect that the runtime milestone remained blocked. Dollar, time, and exchange caps were unset. No actual invoice was verified.

**Suggested change:** Default the launch dialog to a bounded run and require explicit confirmation for an unbounded one. Show estimated usage by role and distinguish estimates from billed cost. Pause and ask when a required milestone stays blocked after a bounded amount of parallel work, even if documentation continues to change.

**Verify:** In a simulated run where docs keep changing but a required check remains blocked, Bridge pauses at the checkpoint. The owner can see the budget and per-role estimate before resuming. Relevant code: [budget checks](../src/agent_bridge/engine.py) and [approval dialog](../src/agent_bridge/tui/app.py).

## AB-006: Check for required test environments before a long run

**Observed in ALM.** Discovery required a verified isolated browser for the walkthrough. The available Mac setup did not pass preflight, and at exchange 125 Bridge finally waited for a disposable Linux guest under OPEN-008.

**Suggested change:** At launch, surface missing required infrastructure as an owner action, with the exact prerequisite and verifier. Offer to run a narrowly scoped provisioning checklist only after explicit authorization and an available toolchain; keep bootstrap, isolation verification, and readiness separate.

**Verify:** When the environment is missing, Bridge surfaces a blocker before an unbounded loop. A booted VM alone does not count as a passed isolation gate; runtime cases remain not run until the verification succeeds.

## AB-007: Make stalled turns and child activity visible

**Observed reliability issue.** ALM stayed `BUILDER_TURN` with OpenCode reporting `busy` for over two hours without Bridge output in one incident. Other turns reached the three-hour timeout. At exchange 196, a separate 30-minute silent interval recovered and a child session showed progress that was not visible in the Bridge stream. Silence alone does not prove a hang; the underlying causes were not established.

**Suggested change:** Show time since meaningful parent or child activity separately from time since the last heartbeat. Add a configurable inactivity alert and pause/recovery policy that preserves an in-flight report and distinguishes provider retries from active child tools.

**Verify:** A quiet parent with an active child is not reported as stalled; a fully silent turn becomes actionable before its full deadline. Relevant code: [OpenCode monitoring](../src/agent_bridge/backends/opencode.py).

## AB-008: Reconcile project estimates with individual session costs

**Confirmed visibility gap, not a billing error.** ALM showed $113.24 across seven sessions while the two sessions the owner opened totaled $23.19 at that checkpoint. The remaining $90.05 reconciled to earlier sessions and the Planner.

**Suggested change:** Label totals as project lifetime, current run, or individual session. Show per-role and per-session estimates, including retired sessions, with a command or link to inspect them. Retain the distinction between API-price estimates and actual billed cost.

**Verify:** The displayed session subtotals reconcile to the same completed-turn project total across rotation and restart.

## AB-009: Compact before rotating when continuity matters

**Proposal prompted by ALM.** The Builder repeatedly crossed its 600k context threshold and the Supervisor crossed its 400k threshold earlier in the run. Bridge schedules rotation from the reported turn context; manually compacting a session does not clear an already queued rotation.

**Suggested change:** Offer optional backend-aware compaction at a turn boundary, recheck context, and rotate only if the session is still over the threshold or compaction cannot be verified. Keep explicit rotation for clean handoffs and account for the compaction call.

**Verify:** A successful compaction below the threshold retains the session ID; failed compaction falls back to rotation and preserves the handoff.

## AB-010: Support milestone-scoped effort overrides

**Confirmed limitation.** The OpenCode backend passes one configured `variant` per role. ALM could not use `high` for routine Builder work and `max` for posting or concurrency inside the same run without changing config and restarting.

**Suggested change:** Add an owner-set effort override for a named milestone or bounded run segment, then fall back to the configured default. Display and log the effective effort per turn. Do not let a free-form agent message silently raise effort.

**Verify:** Routine turns use `high`; the designated milestone uses `max`; the next routine turn falls back to `high`; Supervisor effort is unchanged. Relevant code: [OpenCode invocation](../src/agent_bridge/backends/opencode.py).

## AB-011: Distinguish configured models from observed models

**Observed mismatch.** On Nov 20 Bridge logged Terra for a Builder turn configured for Sol. `_check_models` reports what it observed after the turn; the event does not establish why the provider or backend returned a different model.

**Suggested change:** Show requested and observed models side by side, with an owner-selectable pause before more work if the role requires an exact model match. Distinguish an unreported model from a mismatch.

**Verify:** A mismatched completed turn is labeled accurately and, in strict mode, does not silently start another turn. Relevant code: [model check](../src/agent_bridge/engine.py).

## AB-012: Separate optional feedback from blocking approvals

**Observed workflow issue.** The Supervisor waited on `OWNER_TESTING_FEEDBACK.md` after an advisory sequencing review, even though there was no new deliverable to test. File waits had deadlines that could wake the worker without feedback. ALM's PC-002 subsequently made demo feedback optional for local work.

**Suggested change:** Distinguish optional feedback, a bounded prerequisite wait, and explicit owner approval. Show the exact next action and deadline consequence. A deadline can request attention but must not grant approval or mark a gate passed; independent authorized work may continue.

**Verify:** Optional feedback never blocks independent work. An expired prerequisite wait stays visibly unverified, and a missing explicit approval never becomes an approval on timeout.
