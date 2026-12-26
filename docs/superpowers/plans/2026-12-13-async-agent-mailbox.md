# Agent Mailbox Implementation Plan

> **For agentic workers:** Use `superpowers:executing-plans` to implement this plan task by task after implementation is authorized. Steps use checkbox (`- [ ]`) syntax for tracking. This document authorizes no execution, delegation or Git operations.

**Goal:** Let a manager work or sleep while direct children run, exchange messages in either direction and act on each result as soon as it is ready.

**Architecture:** Give each manager run one in-process mailbox with an inbox per participant. The existing runner owns execution and cleanup. The receiving agent thread commits notifications to memory and uses the same readiness condition for mail and long-running tools.

**Tech Stack:** Python 3.12 in `.sglang`, smolagents, threading, asyncio, FastAPI, Session Hub, React, Next.js, TypeScript, pytest and Node's test runner.

**Spec:** [Agent Mailbox product requirements and design](../specs/2026-12-13-async-agent-mailbox-design.md), sections 1–10. Read both documents. This plan adopts the proposed names and defaults for estimation and implementation review.

**Baseline:** Revised on 2026-12-18 against `e3d2822`, the commit that first tracks both documents. They were drafted against `9c9d24e`. Line numbers cite `e3d2822` and will drift once work starts, so symbols are authoritative.

## Global Constraints

- Keep `dispatching_parallel_agent(child_id, task)` singular. Validate exact IDs and at least 10 non-whitespace task characters. Preserve strict parsing, one parallel stage, independent calls only and the existing permission wrappers.
- Use the configured `manager_agent_max_parallel_children` across model steps. Repository YAML currently sets 3 and `manager_agent_child_timeout_seconds` to 72000. Never substitute those values for the loaded settings. Preserve the loader's existing fallbacks.
- Questions and progress are non-blocking. No peer messaging, automatic redispatch, implicit reply requirement, polling by the model, new public endpoint, broker or second replay log.
- Keep `async_tool_execution.enabled` and its timeout threshold independent. Preserve coordinator semantics, top-level basic behavior, Answer-now, provider parity, immutable session prefixes and append-only history.
- Every manager entry gets the same mailbox: text and Vision Agent streaming, the synchronous path and Cycle message steps. Cycle stages admission, streams `run_stream` and waits for run-scope cleanup on stop (`backend/cycle/executor.py:674–706`, `:834–850`).
- Render each new prompt branch the same way in `initialize_system_prompt` and in the startup validator `_validate_configured_profile_prompts`. Startup must fail on undefined variables, legacy syntax in native prompts and unselected business tool names.
- A run owns its exact sessions, scopes and workers through cleanup. No abort-all, dependency source edits, unapproved Git operations or per-task summary files. Treat each passing task as a review checkpoint. Never deploy a partially integrated task.
- Paths are repository-relative. Run Python commands from the root and Node commands from `frontend/` with a Node version supporting `--experimental-strip-types`. Use existing dependencies. Run each named red command again after its implementation. An expected red run must fail for the stated contract, not an unrelated setup error.

## Review Focus

| Risk | Required behavior | Test owner |
| --- | --- | --- |
| The last pending item appears between checking and sleeping | No lost notification even with the other source idle | T3 |
| A reply arrives as the child submits its report | Exactly one ordering wins, with no silently lost accepted instruction | T2, T7 |
| Two steps reuse a provider call ID or a child session | Route messages, aborts and UI events to the original assignment | T2, T9, T10 |
| A producer append succeeds and then raises, or reset waits on a worker waiting for reset | Reconcile the exact append and complete cleanup once without deadlock | T4, T8 |
| Stop lands between receiving multiple results and yielding the first event | Preserve committed results exactly once through rollback and compact | T5, T8 |
| A stop source only sets a flag while the receiver sleeps | The wait re-checks abort state on a bounded interval and exits without inference | T3, T8 |
| A child shell is still settling, resetting or holding its producer when redispatched | Return `child_busy` without slot, counter or anchor changes | T4, T6 |
| The abort request is cancelled after quiescence and before the reset | The settlement owner still resets once and releases the slot. A failed reset quarantines the context and still releases it | T8 |
| An instruction is queued just before the child times out | The child transcript never shows it, and the manager card shows `delivery_failed` once | T9, T10 |

## Baseline anchors at `e3d2822`

Code changes after the draft that touch this plan:

| Change | Location | Owner |
| --- | --- | --- |
| Startup render check of the enabled `manager_agent` and `basic_agent` system prompts. It uses `StrictUndefined`, a fixed variable set and business-tool stubs for the empty, default and single-tool selections. It rejects legacy syntax in native prompts and unselected business tool names | `backend/agent/agent_runner.py:3993` in `AgentRunner.__init__`, `:4139–4276` `_validate_configured_profile_prompts` | T7 |
| The runtime leak check now runs after the MCP gateway text is appended and uses `_business_tool_names_in_text` | `agent_runner.py:91`, `:1752–1756`, `:1775–1777`, `:1792–1805` in `initialize_system_prompt` (`:1705`) | T7 |
| The catalog rejects business tool names in gateway text, protocol prompts and profile `instructions`, and rejects empty selection names | `backend/agent/tool_configuration.py:229–234` and `:291–315` in `BusinessToolCatalog.__init__`, `:465–469` in `_normalize`, `:594–606` and `:613–615` in `build_business_tool_catalog` | T7 |
| Startup stays fatal on `AgentToolConfigurationError` or `ValueError` and now also shuts down local memory and the LLM service | `backend/main.py:272–275`, `:281–284` | T7 |
| Session creation returns the configuration error's own status. `abort_child_agent` keeps 409 for `SessionBusyError` and now returns the configuration error's own status | `backend/api/agent.py:1443–1448` in `agent_chat`, `:1757–1760` in `abort_child_agent` | T7, T8 |
| Manager guidance to delegate web retrieval, naming tools only when selected and guarded by `test_manager_agent_web_delegation_guidance_never_leaks_unselected_tools` | `config/config-agent-prompts.yaml:99`, `:132–134` | T7 |
| Vision Automation cleanup-token consumption and recovered history placeholders | `agent_runner.py:7852`, `:8147–8154`, `:8178`, `:8188`, `:9107–9116`. `backend/api/agent.py:39`, `:298–304`, `:308`, `:314`, `:637–640`, `:795–797`, `:1101–1103`, `:1372–1373`, `:1381`. `frontend/src/lib/text-agent-session-handlers.ts:22`, `:29–32`, `:118–126`, `:199`, `:209`, `:226`, `:267`, `:275` | Keep intact in T6, T8 and T10 |
| SGLang hang diagnostics, `hd256_2cta_tmem_sync_fix` and edit-block fixes | `backend/config.py:1028–1039`, `:1046`, `:1087–1092`, `:2749–2845` in `_parse_sglang_config`, `config/qwen4-radixArk-NVFP4-config-infer.yaml`, `backend/tools/` and `config-agent-prompts.yaml:542` | None. `AgentConfig` is unchanged |

Unchanged anchors that later tasks replace or extend: per-step cap `agent_runner.py:2583`, aggregate formatter `:2137`, last-dispatch pointer `:2756–2777`, dispatch exclusion `:1305–1311`, tool-only final guard `:2265–2300`, combined admission and execution `:5026–5304`, explicit child abort `:4878–4929`, quiescence `:4819`, compact tail pairing `:9222`, blackboard prompt text `config-agent-prompts.yaml:124`, `:160` and `:172–173`, and compaction exclusions `:444` and `:490`.

## File and ownership map

| Files | Responsibility |
| --- | --- |
| `backend/config.py`, `config/config-agent-operation.yaml` | Validated mailbox limits and concurrency comments |
| New `backend/agent/agent_mailbox.py` | Immutable envelopes, authenticated endpoints, reservations, capacity, queue and finalization transitions |
| New `backend/agent/run_inbox.py`, existing `backend/agent/async_tool_manager.py` | Ordered readiness, waits and background completion integration |
| New `backend/agent/agent_messages.py` | Typed memory step, formatting and model-facing snapshots |
| `backend/agent/agent_runner.py`, `backend/agent/orchestrator.py` | Split admission from execution, connect run ownership, tool processing, history, progress and shutdown |
| `backend/agent/tool_configuration.py`, `backend/agent/local_llm_model.py`, `config/config-agent-prompts.yaml`, `config/compatibility/legacy-agent-prompts.json` | Control tool visibility, schema validation, prompt parity, startup render checks and compaction exclusions |
| `backend/agent/tool_feedback_omission.py` | Selective projection of historical successful reports |
| Frontend files listed in T10 | Live and replayed manager cards, child transcript and Cycle bubbles |
| `backend/cycle/executor.py`, `backend/api/agent.py` (verify only) | Cycle stop and cleanup barrier, child abort HTTP mapping |
| Tests listed in each task, `README.md`, `README.en.md`, `AGENTS.md` and `docs/specs/tool-feedback-omission.md` | Contract coverage and current guidance |

Implement T1–T11 in order. Code snippets below are assertion excerpts inside the named tests. Construct their values through the interfaces and fixtures described in each task. T1–T5 establish independently testable internals. T6–T8 enable the control flow and lifecycle together. T9–T10 expose events. T11 proves the complete contract. Keep the current public behavior until the relevant integration task switches it over.

## Task 1 — Validate mailbox settings (A5, A8)

**Files:** Modify `backend/config.py`, `config/config-agent-operation.yaml` and `tests/test_agent_operation_config.py`.

**Interfaces:** `ConfigLoader._parse_agent_config() -> AgentConfig` produces `AgentConfig.mailbox: AgentMailboxConfig`. Add a dataclass using `field(default_factory=AgentMailboxConfig)` on the parent.

- [ ] Add `test_mailbox_defaults_and_custom_yaml` and `test_mailbox_rejects_invalid_limits`. Use temporary overall and operation files as in `tests/test_async_long_timeout_tools.py`. Load the real configuration, then omitted, overridden and malformed sections.

```python
assert (defaults.max_pending_messages_per_recipient, defaults.max_message_chars) == (64, 4096)
assert (custom.max_pending_messages_per_recipient, custom.max_message_chars) == (2, 8)
for invalid in (True, False, 0, -1, 1.5, "64", None):
    with pytest.raises(ValueError, match="max_message_chars"):
        AgentMailboxConfig(max_message_chars=invalid)
```

- [ ] Run `.sglang/bin/python -m pytest -q tests/test_agent_operation_config.py -k mailbox`. Expect missing configuration support.
- [ ] Add `agent.mailbox.max_pending_messages_per_recipient: 64` and `agent.mailbox.max_message_chars: 4096` as nested YAML. Reject a non-mapping and require positive integers excluding booleans in both constructor and loader. Use raw values before coercion. Update the child limit comment to describe active assignments across steps.
- [ ] Rerun the focused command and `.sglang/bin/python -m pytest -q tests/test_agent_operation_config.py tests/test_async_long_timeout_tools.py -k 'config or mailbox'`. Require success with ordinary async execution both enabled and disabled.

## Task 2 — Own identity, capacity and message queues (A2–A4, A7–A8)

**Files:** Create `backend/agent/agent_mailbox.py`, `backend/agent/run_inbox.py` and `tests/test_agent_mailbox.py`.

**Interfaces:** Define `AgentMailbox(owner: object, run_id: str, limit: int, config: AgentMailboxConfig)` with `manager: Endpoint`. An endpoint carries an unforgeable owner binding and a `RunInbox`. Use frozen records for `Reservation`, `Envelope`, `SendReceipt` and `Capacity`. A reservation carries dispatch ID, call ID, child ID, assignment ID when granted, status and rejection reason. A receipt carries status, message ID on success and a safe error on failure. Capacity carries limit, active, available, active identities with execution phase, and cumulative completed, failed, timeout and aborted counts. Track admission rejections separately. Keep mutable state private. The mailbox must not import the runner.

- [ ] Add `test_reserve_in_order_across_steps`, `test_assignment_address_survives_name_reuse_safely` and `test_send_before_close_or_close_before_send`. Exercise duplicate names, a busy name, an invalid owner, both lock orderings and two independent managers with the same child name.

```python
assert [d.status for d in decisions] == ["reserved", "skipped"]  # two of three occupied
assert snapshot.active + snapshot.available == snapshot.limit == 3
assert late.status == "assignment_closed"
assert foreign.status == "invalid_target"
assert new_assignment.assignment_id != previous.assignment_id
assert (instruction_admitted, final_accepted) in {(True, False), (False, True)}
```

- [ ] Add `test_queue_limits_and_retry_identity` and `test_question_does_not_block_final`. Fill a two-item inbox, retry the same send, send identical text under a new ID, and count Unicode code points including whitespace. Assert `mailbox_full`, `message_too_long` and `invalid_reply_to` separately. A terminal result must still fit. Reject blank bodies and spoofed senders.
- [ ] Run `.sglang/bin/python -m pytest -q tests/test_agent_mailbox.py`. Expect missing types or transitions.
- [ ] Create the queue portion of `RunInbox` now. Provide `publish(kind: str, payload: object) -> int`, `take_ready() -> tuple[ReadyItem, ...]`, `ack(seq: int) -> None` and `has_pending() -> bool` over an ordered deque and claimed records. Share one reentrant lock across endpoints in a domain. Stamp immutable envelopes with the sequence assigned on enqueue. T3 adds the condition, work counters and tool adapter.
- [ ] Implement `reserve(dispatch_id: str, candidates: list[tuple[str, str]]) -> list[Reservation]`, where tuples are call ID and child ID. Under one domain lock, reject every occurrence of a duplicate, reject busy names, and freeze this step's remaining quota. Use opaque unique assignment IDs. Implement `activate(assignment_id: str, child_run: object) -> Endpoint`, `rollback(assignment_id: str) -> None` and `snapshot() -> Capacity`. Bind the exact child object by identity. Reject stale callbacks. Do not backfill skipped calls.
- [ ] Implement `send(sender: Endpoint, assignment_id: str, kind: str, body: str, *, send_key: tuple[str, int, str], reply_to: str | None = None) -> SendReceipt`. Scope the key to the endpoint, run, model step and sending call. Derive the recipient from the relationship. Child tools supply their own bound assignment. Validate ownership before looking up replies. Return the original receipt on an identical retry, reject changed arguments under that key. Reserve ordinary capacity until acknowledgement.
- [ ] Define `Envelope` with `message_id, seq, assignment_id, kind, sender, recipient, body, reply_to` and the originating dispatch and call IDs. Carry structured status separately for results. Implement `try_finalize(endpoint: Endpoint) -> bool`, `settle(assignment_id: str, status: str, report: str, error: str) -> bool` and `close_for_stop() -> None`. Serialize send, closing admission and final checks under the same lock. Settlement emits undeliverable downlink IDs before the single terminal result, releases the slot and increments one counter atomically. Retain closed IDs only for this run. Keep unsettled child slots until T8 permits release.
- [ ] Rerun the focused tests. Require zero duplicate deliveries and a distinct result for each accepted assignment even when call IDs repeat in different steps.

## Task 3 — Wake on either work source (A2, A5, A6)

**Files:** Extend `backend/agent/run_inbox.py` and `backend/agent/async_tool_manager.py`. Add `tests/test_run_inbox.py` and extend `tests/test_async_long_timeout_tools.py`.

**Interfaces:** T2 endpoints each own `RunInbox(lock: threading.RLock)` using the domain lock. Standalone tools use a private inbox. Add optional keyword `inbox: RunInbox | None = None` to `AsyncToolManager.__init__`.

- [ ] Write `test_check_then_sleep_cannot_lose_mail`, `test_tool_and_mail_one_order`, `test_drained_item_still_blocks_final`, `test_abort_wakes_idle_receiver` and `test_flag_only_stop_ends_idle_wait`. Use barriers to publish just before sleep, while waiting and during a drain. A fake tool can follow `_GatedTimeoutTool`. Parameterize the flag-only test over `AgentSession.abort()`, `abort_manager.abort(session_id)`, `run_abort_manager.abort(scope_id)`, `AgentSession.request_answer_now()` and `interrupt_switch`, with no `wake()` call.

```python
assert [item.kind for item in batch] == ["question", "tool_result", "result"]
assert inbox.has_pending() and not mailbox.try_finalize(manager)
assert inference_count_during_wait == inference_count_at_pause
assert not waiter.is_alive()  # after stop and bounded test join
assert wake_calls == 0 and not flag_waiter.is_alive()  # flag only, bounded join
```

- [ ] Run `.sglang/bin/python -m pytest -q tests/test_run_inbox.py tests/test_async_long_timeout_tools.py`. Expect missing shared readiness support.
- [ ] Extend the T2 queue with `wait(check_abort: Callable[[], bool], poll_interval: float = WAIT_POLL_SECONDS) -> None` and `wake() -> None`. A `ReadyItem` holds receive sequence, kind and payload. Stamp mail at publication. Use a condition predicate over running work, queued and claimed records, and shutdown. Bound each condition wait by `poll_interval` and call `check_abort()` outside the lock between waits, as `wait_for_next_completion` does (`async_tool_manager.py:402–421`). Production passes `_is_run_aborted` (`agent_runner.py:1264`). Most stop sources only set flags: `abort_session` (`agent_runner.py:10515`, also reached from `CycleExecutor.stop`), `_dispose_session_pinned` (`:8577`, also reached from `AgentRunner.shutdown`), `_wait_for_child_run_quiescence` (`:4832–4835`), `request_answer_now` (`:3561`), `abort_active_runs` (`:3649`) and `AsyncToolManager.cancel_and_join`. `wake()` only shortens latency. Define `WAIT_POLL_SECONDS` once as the current 0.1 s default of `wait_for_next_completion` and reuse it there. It bounds liveness and is not a tuning setting. Transfer a snapshot into claimed state, retain it through history commit and acknowledge in order. Retry unacknowledged items by sequence. Never run model, Hub, network or join operations under the lock.
- [ ] Make tool registration and completion use the same condition lock for the selected endpoint. Register work before thread start, undo on start failure and replace running work with its completion in one critical section. Expose running and undelivered tool counts to T2. Tool cancellation only closes its own submissions. Preserve standalone `drain_completed` and `wait_for_next_completion` semantics without letting them consume mailbox items. Use one consumer for a mixed inbox. Signal on cancellation, failure and shutdown.
- [ ] Rerun the command. Require original tool-only ordering, Stop and early-final tests to pass. Verify both wake directions with the other source deliberately gated.


## Task 4 — Separate child admission from execution (A1, A7, A9)

**Files:** Modify `backend/agent/agent_runner.py` and `tests/test_manager_agent_dispatch.py`. Reuse `tests/test_agent_child_capabilities.py`.

**Interfaces:** Keep `_dispatching_parallel_agent_for_session` as an awaitable composition for existing direct callers. Extract `_admit_child(manager_session: AgentSession, child_id: str, task: str, *, turn_dispatch_id: str, call_id: str, assignment_id: str | None = None) -> ChildAgentRun` and `async _execute_admitted_child(child_run: ChildAgentRun) -> ManagerChildDispatchOutcome`. Reuse `child_session_identity`.

- [ ] Write `test_admission_returns_before_first_child_token`, `test_start_failure_releases_exact_reservation`, `test_busy_child_shell_returns_child_busy` and `test_assignment_append_then_raise_keeps_one_anchor`. Gate the report coroutine and inject failures in shell construction, producer claim, assignment append, pending projection and thread start. For busy shells cover an unset `terminal_event`, a pending explicit-abort reset, an active run scope or producer, a quarantined context and a retained replay ID.

```python
assert run.child_session_identity is runner.sessions.get(run.child_run_id)
assert run.assignment_anchor_visible and not run.terminal_event.is_set()
assert not first_token.is_set()
assert anchor_count <= 1
assert available_after_rollback == available_before_admission
assert busy.status == "child_busy" and child_session_id not in busy.error
```

- [ ] Run `.sglang/bin/python -m pytest -q tests/test_manager_agent_dispatch.py tests/test_agent_child_capabilities.py`. Expect the new split-admission tests to fail first.
- [ ] Move validation, creation/reuse, immutable snapshot and derived capability checks, producer claim, assignment anchor and pending projection into `_admit_child`. Add optional `assignment_id` to `ChildAgentRun` and the existing assignment event. Preserve narrow locks and exact-object rollback in `_rollback_child_admission`. Retain the existing terminal reconciliation fields and authoritative Hub record.
- [ ] Turn every `SessionBusyError` raised before the admission commit into a `child_busy` result. The sources are an identity collision, a foreign or unsettled run, a pending explicit-abort reset, an active scope or producer, the `put_if_absent` race and the producer claim (`agent_runner.py:5061–5099`, `:5154`, `:5181`). Use reason `active_assignment` with that assignment ID when this run's mailbox holds the name, otherwise `context_unavailable`. Roll back the exact reservation, publish no anchor and leave slots and terminal counters unchanged. Count it with the other admission rejections and keep internal session IDs out of model text. Today `execute_tool_call` reports these errors as ordinary failures quoting the session ID (`orchestrator.py:182–184`).
- [ ] Move execution, `asyncio.wait_for`, targeted cleanup, empty-report failure, terminal recording and manager update into `_execute_admitted_child`. Reuse `_run_child_agent_to_final_report` and `_wait_for_child_run_quiescence`. A projection exception after a durable terminal cannot turn success into failure. Keep `terminal_event` independent of mailbox settlement.
- [ ] Add `_launch_child(manager: AgentSession, reservation: Reservation, task: str, mailbox: AgentMailbox) -> ChildWorker`. A `ChildWorker` owns the exact run, a tracked thread, a start gate and a completion signal. Bind the child endpoint before allowing its first model call. Register ownership before start, open the gate only after successful submission, and return without joining. Run the child coroutine on the worker's own loop, following the runner's existing blocking bridge. Use explicit child context, never the manager's mutable model, request ID, abort scope or top-level task suffix. Preserve the existing MCP host-loop bridge.
- [ ] On pre-start failure use existing anchor reconciliation and undo T2's slot after cleanup. Add the basic `_settle_child_worker(worker: ChildWorker, outcome: ManagerChildDispatchOutcome) -> None` now. After the child execution scope exits and the Hub releases the producer, pass normal completion or post-start failure to T2 settlement. T8 extends this with reset and cancellation barriers. Keep the supervisory thread separate from the child inference worker. The manager joins finished supervisors outside the lock. Retain a completion record for T6 even if the worker ends before the receipt is committed.
- [ ] Rerun the command. Require all existing direct lifecycle, capability, exact-producer, abort and anchor rollback tests to stay green. In tests always release gates and join workers in teardown.

## Task 5 — Commit and serialize independent notifications (A2, A6, A10)

**Files:** Create `backend/agent/agent_messages.py` and `tests/test_agent_message_history.py`. Modify `backend/agent/agent_runner.py`, `backend/agent/tool_feedback_omission.py`, the `compaction` section of `config/config-agent-prompts.yaml`, `tests/test_native_compact_committed_tail.py`, `tests/test_tool_feedback_omission.py` and `tests/test_compact_prompt_control.py`.

**Interfaces:** `AgentMessageStep(MemoryStep)` stores an immutable T2 envelope, its rendered content, timing and optional projected content. Provide `format_receipt(reservation: Reservation, capacity: Capacity) -> str`, `format_notification(envelope: Envelope, capacity: Capacity | None) -> str` and `projected_agent_message(step: AgentMessageStep) -> str`. No queue, session, token or worker references in memory. `format_notification` emits one envelope per notification, mirroring `format_async_completed_message` (`async_tool_manager.py:178–190`). It writes the line `[System Notification: Agent Mailbox delivery — not a new user request.]`, then `<agent_mailbox_message ...>` with the header fields as attributes, the body and `</agent_mailbox_message>`. A drain's capacity snapshot follows the last closing tag.

- [ ] Add `test_native_receipt_precedes_result`, `test_legacy_notifications_append_without_new_user_turn`, `test_stop_after_first_yield_keeps_whole_drain` and `test_compact_tail_preserves_new_mail_once`. Include identical text in two messages with distinct IDs and a report longer than the UI preview.

```python
assert [(m.name, m.tool_call_id) for m in tool_messages] == [
    ("dispatching_parallel_agent", "c1"), ("read_file", "c2")]
assert [m.role for m in delayed] == ["user", "user"]
assert [s.envelope.message_id for s in preserved] == ["m1", "m2"]
assert compact_text.count("unique-report-tail") == 1
```

- [ ] Add `test_only_oversize_successful_report_body_is_omitted`. Check exact threshold, one character over, failed, aborted, timed out, progress, question, instruction, reply and mixed legacy blocks. Assert original content, IDs, history roles and journal remain intact. Assert snapshot invalidation and existing boundary reason when omission commits.
- [ ] Add `test_compaction_excludes_mailbox_notifications`. Require `compaction.compact_user_instruction` and `compaction.compact_control_user_instruction` to name `<agent_mailbox_message>` beside `<background_tool_result>`, and `build_compact_control_instruction` (`backend/compact/prompt_control.py:38`) to keep it. The reliable and cache-first compact bodies must carry the rendered envelope as a history `user` message. Keep the background assertions in `tests/test_async_long_timeout_tools.py:316–318`.
- [ ] Run `.sglang/bin/python -m pytest -q tests/test_agent_message_history.py tests/test_native_compact_committed_tail.py tests/test_tool_feedback_omission.py tests/test_compact_prompt_control.py`. Expect missing notification history support.
- [ ] Implement serialization beside `AsyncToolResultStep` handling in `write_memory_to_messages`, `_session_memory_to_messages`, `_extract_sync_steps`, `_emit_memory_steps`, `_run_basic_stream` and `AgentSession.rollback_run_state`. Use explicit internal source labels, JSON-escaped fields, complete report text and typed status. Native uses a user-role internal notification. Legacy uses the existing observation conversion. Never create another TaskStep, time reminder, tool result, public content delta or synthetic user turn.
- [ ] Add `_commit_ready_items(items: tuple[ReadyItem, ...]) -> list[object]` on `SmartToolCallingAgent`. Commit in receive order, reuse `_commit_async_results` for a tool item, append each new mail step once and acknowledge after append. If a retry follows an append fault, reconcile by message ID before appending. Finish the entire drain before yielding any event. Emit one latest capacity snapshot on the last manager notification in the drain. Avoid duplicating the same message as both a user-visible observation and a timeline message.
- [ ] Preserve `_append_native_compact_committed_tail` pairing checks. For stale legacy snapshots missing committed notifications, invalidate the affected cached source and reconstruct from canonical memory before compact. Preserve native anchors when a valid suffix can be appended. In `commit_historical_tool_feedback` project only eligible successful report bodies at ordinary top-level admission. Protect control receipts and all mixed legacy blocks containing them.
- [ ] Extend both INTERNAL INSTRUCTION EXCLUSION paragraphs (`config/config-agent-prompts.yaml:444`, `:490`). Mailbox notifications are system deliveries, never user requests. Keep the facts they carry, such as reports, questions, progress, manager instructions and delivery failures, in sections 3–5 and 7, never in section 6. Keep the rule in YAML. The reliable path reads `compact_user_instruction`, and the cache-first path appends `compact_control_user_instruction` through `build_compact_control_instruction`.
- [ ] Rerun the focused command and `.sglang/bin/python -m pytest -q tests/test_native_agent_memory.py tests/test_agent_turn_context.py tests/test_compact_orchestrator_cache_first.py`. Require no prefix mutation, orphan tool response or repeated report.

## Task 6 — Make dispatch non-blocking and integrate the agent loop (A1, A2, A5–A7)

**Files:** Modify `backend/agent/agent_runner.py`, `backend/agent/orchestrator.py`, `backend/agent/agent_mailbox.py`, `tests/test_manager_agent_dispatch.py`, `tests/test_native_execution_regressions.py`, `tests/test_tool_feedback_omission.py` and `tests/test_orchestrator.py`, `tests/test_agent_child_capabilities.py` and `tests/test_agent_mcp_integration.py`. Create `tests/test_agent_mailbox_runtime.py`.

**Interfaces:** `SmartToolCallingAgent._run_stream` owns `_active_mailbox_endpoint: Endpoint | None`. Add `_process_dispatch_stage(calls: list, dispatch_id: str, progress: OrchestrationProgress) -> list[ToolResult]` and `_collect_ready(*, paused: bool, can_infer: bool) -> list[object]`. Use T2 reservations, T3 readiness, T4 launch and T5 serialization.

- [ ] Replace aggregate expectations with `test_parser_to_individual_dispatch_receipts`, `test_native_last_skipped_has_only_own_receipt` and `test_failed_sibling_is_an_independent_result`. Keep actual parser fixtures and `_retain_native_output`. For direct `process_tool_calls` fixtures bind the same scoped endpoint as production, append the action, drain ready items and close in teardown. Never install a production blocking fallback for these tests.
- [ ] Migrate direct parser fixtures in child capability and MCP integration tests too. The stateful MCP fixture currently reads two child memories immediately after `process_tool_calls`. Have the scripted children call `final_answer` explicitly after using MCP, await both independent results without blocking the MCP event loop and retain the expected values `["51", "0"]`, two connections and exact grants. Keep the duplicate-ID test's zero capability allocations.
- [ ] Add `test_manager_can_work_and_redispatch_while_b_is_gated` and `test_one_stage_with_sync_async_and_dispatch`. Issue calls for A and B, then a manager read. Release A only, dispatch C, and finally release B. Cover a single dispatch, rejected duplicate subset, all skipped, disabled async tools and a child that completes before its own receipt.

```python
assert manager_read_done.is_set() and not release_b.is_set()
assert "A-report" in next_manager_input and "B-report" not in next_manager_input
assert [r.status for r in first_receipts] == ["running", "running"]
assert len(plan["stages"]) == 1
assert done_ids.count(original_orchestration_id) == 1
```

- [ ] Run `.sglang/bin/python -m pytest -q tests/test_agent_mailbox_runtime.py tests/test_manager_agent_dispatch.py tests/test_native_execution_regressions.py tests/test_orchestrator.py`. Use bounded watchdogs with teardown. Expect the current synchronous path to miss the read-before-release assertion.
- [ ] Create the domain for a manager at run entry using the exact session and owned scope. `_run_stream` serves the streaming API, the synchronous path and Cycle message steps, so all three get it. Bind an already admitted child's endpoint at its run entry. Add `AgentRunner._close_mailbox_run(mailbox: AgentMailbox, *, cancel: bool) -> None` to stop new submissions, unwind owned work and join supervisors on every exit. Release the manager run scope only after it returns, so the Stop API, Cycle's `wait_for_agent_request_run_cleanup` (`agent_runner.py:8016`) and disposal barriers also cover child settlement. Restore prior bindings in `finally`. Construct a mailbox even when background tools are disabled. Keep standalone basic and coordinator paths unchanged.
- [ ] Retain whole-turn parser validation. Preflight singular and multiple dispatches before any worker launch. Allocate `turn_dispatch_id` and one `OrchestrationProgress` per model step. Use T2's ordered decisions and T4's launch in the registered dispatch path. Remove the old blocking `forward` bridge from live dispatch and exclude accepted launches from `sync_calls`. A call without the exact bound context must fail closed. Start background work before joining synchronous siblings. Keep plan metadata for rejected and skipped calls and show their own statuses.
- [ ] Build one `CanonicalToolResult` per original call in input order. A successful launch returns `running` with the assignment address. A failed, `child_busy` or skipped admission has no later success. Preserve unrelated ordinary tool and image handling. Remove the aggregate formatter, last-dispatch pointer and sibling exemption logic. Emit the capacity snapshot once after each step's dispatch decisions.
- [ ] Keep each originating progress object reachable by assignment. On terminal consumption update its original call, emit `orchestration_update`, then `done_if_settled()`. Add a one-shot flag to `OrchestrationProgress`. Emit `manager_dispatch_completed` once all dispatch decisions in that group are terminal, independently of ordinary tools. Never gate delivery on either summary.
- [ ] After appending the action and its matching receipts, call `_collect_ready`. Immediately before building the next model input, drain arrivals since the prior check. Clear the pause flag on actual delivery. If paused with work and budget, wait on T3's condition. Preserve the old no-work exit, parser error and step-budget branches. Never yield a terminal notification before its receipt even on immediate completion or Stop.
- [ ] Extend the existing single-`final_answer` branch to call `try_finalize` under the endpoint lock before executing the tool. On rejection record a failed paired response with active, undelivered and tool counts, emit no final content, and let the model reconsider after delivery. Keep the existing tool-only feedback when no mailbox is bound. Never auto-submit the rejected answer.
- [ ] Rerun the focused command plus `.sglang/bin/python -m pytest -q tests/test_async_long_timeout_tools.py tests/test_tool_feedback_omission.py`. Verify no progress summary appears twice or before settlement.

## Task 7 — Offer role-specific send tools and prompts (A3–A6, A8, A12)

**Files:** Modify `backend/agent/agent_runner.py`, `backend/agent/local_llm_model.py`, `backend/agent/tool_configuration.py`, `config/config-agent-prompts.yaml` and `config/compatibility/legacy-agent-prompts.json`. Extend `tests/test_agent_mailbox_runtime.py`, `tests/test_multi_agent_config.py`, `tests/test_manager_agent_dispatch.py`, `tests/test_native_prompt_completeness.py` and `tests/test_agent_tool_configuration.py`, `tests/test_agent_tool_runtime_integrity.py` and `tests/test_running_linux_gui_skill.py`.

**Interfaces:** Expose `send_child_message(assignment_id: str, message: str, reply_to: str | None = None) -> str` only to managers. Expose `send_manager_message(kind: str, message: str) -> str` only to a direct child. Return a serialized T2 receipt. Map rejected receipts to failed tool status.

- [ ] Add `test_control_tool_visibility_by_context`, `test_nonblocking_question_and_reply`, `test_late_reply_and_wrong_owner` and `test_message_parser_rejects_invalid_sibling_before_side_effects`. Parameterize both protocols and both async-tool settings. Exercise manager, child, standalone basic, routed basic and both coordinators.

```python
assert manager_names & sends == {"send_child_message"}
assert child_names & sends == {"send_manager_message"}
assert not (standalone_names | coordinator_names) & sends
assert child_next_request.is_set() and not reply_released.is_set()
assert received_by_b == ["instruction-b", "reply-b"]
assert received_by_a == []
assert late_receipt.status == "assignment_closed"
```

- [ ] In `tests/test_agent_tool_configuration.py` add `test_startup_validation_covers_every_mailbox_context`. Construct `AgentRunner` under both protocols. Inject a child-only branch that names an unselected business tool, and another that reads an undefined variable. Expect `tool_prompt_render_failed` during construction, before any session, dispatch or reset.
- [ ] Run `.sglang/bin/python -m pytest -q tests/test_agent_mailbox_runtime.py tests/test_multi_agent_config.py tests/test_native_prompt_completeness.py tests/test_agent_tool_configuration.py`. Expect missing controls and obsolete prompt assertions.
- [ ] Add both names to `SPECIAL_TOOL_NAMES`, keep them out of selectable business tools and MCP grants. Register session-bound wrappers in `_build_profile_agent`. Use `session.is_child_context` to shape the child's fixed schema even during reset. Resolve the current endpoint at invocation. Enforce ownership again in T2. Do not use model arguments for sender, task scope or status.
- [ ] Extend `_validate_configured_profile_prompts` (`agent_runner.py:4139–4276`) to render every context production uses. These are the manager with `final_answer`, `dispatching_parallel_agent` and `send_child_message` stubs, a direct-child `basic_agent` with `final_answer` and `send_manager_message`, and a standalone or routed `basic_agent` with `final_answer` only. Put these stubs in `tools` and `prompt_visible_tools`, never in `selected_business_tools`, and keep the existing candidate plans. Gate mailbox text on real visibility, such as `'send_manager_message' in tools`, and avoid new template variables. Pass any unavoidable variable from both renderers, because `populate_template` also uses `StrictUndefined`. The validator renders only the active protocol, so the new test constructs both. Child creation and reset re-render the basic prompt and fail with `AgentToolConfigurationError` (`test_abort_child_endpoint_preserves_tool_configuration_error_status_code`), so startup must catch the failure first.
- [ ] Update exact tool lists in `test_manager_dispatch_tool_is_constructed_once` and the GUI skill prompt test. Place `send_child_message` immediately after dispatch and before MCP tools. Retain the single dispatch construction, standalone basic list, and existing single final-answer reminder assertions. Extend the manager profile allowlist consistently.
- [ ] Set `additionalProperties=false` in `_tool_json_schema`, require exact fields and enforce the child kind enum `progress|question`. Check the same constraints on legacy calls before any side effect. Invalid schema yields precise parser feedback. Runtime target and capacity errors stay local to the sending call. Handle both single and mixed sends through a common control-call branch before the regular single-tool shortcut. Execute validated sends in model order on the agent thread with a bound step and call context. Pass a typed receipt to the branch before rendering to text. Avoid the generic executor path that currently marks any ordinary string return as completed. No inherited thread-local state in the orchestration pool is needed.
- [ ] In both prompt sources, replace aggregate instructions with the rules in SPEC 4–6. Tell managers to copy assignment IDs, handle stale addresses, continue independent work or pause without a tool, and read all pending results before finalizing. Explain that questions may outlive the task and replies are optional. Keep the self-contained English briefing and report format. Gate child instructions by actual control visibility. Render mailbox guidance outside the ordinary async-tool conditional. Never name business tools in mailbox text. Profile `instructions` may not name them at all (`tool_configuration.py:300–315`), and templates may name them only inside `selected_business_tools` gates. Keep the manager web-retrieval sentence and gated block (`config-agent-prompts.yaml:99`, `:132–134`) and `test_manager_agent_web_delegation_guidance_never_leaks_unselected_tools`.
- [ ] Rerun the command plus `.sglang/bin/python -m pytest -q tests/test_native_tool_prompt_audit.py tests/test_text_tool_protocol.py tests/test_agent_tool_runtime_integrity.py tests/test_running_linux_gui_skill.py tests/test_manager_agent_dispatch.py tests/test_cycle_tool_configuration.py`. Require consistent schema, prompt and execution visibility with empty business tool selections.


## Task 8 — Finish, cancel and release exactly once (A4–A7, A9)

**Files:** Modify `backend/agent/agent_runner.py`, `backend/agent/agent_mailbox.py`, `tests/test_agent_mailbox_runtime.py`, `tests/test_manager_agent_dispatch.py`, `tests/test_agent_stop_api.py` and `tests/test_cycle_executor.py`. Verify against `backend/api/agent.py` (`abort_child_agent`) and `backend/cycle/executor.py`. Change them only when a test proves a gap.

**Interfaces:** Extend T4’s `_settle_child_worker` and T6’s `_close_mailbox_run` on `AgentRunner`. Consume T4 worker ownership and call T2 settlement. The settlement owner also performs the explicit-abort reset. It is the supervisor for mailbox launches and the awaiting composition for direct `_dispatching_parallel_agent_for_session` callers. Bound joins in tests only. Production must retain ownership when cleanup is still pending.

- [ ] Add `test_child_abort_during_manager_wait`, `test_stop_between_reserve_and_registration`, `test_explicit_reset_has_no_circular_wait`, `test_cancelled_abort_request_still_resets_and_releases`, `test_reset_failure_quarantines_and_releases`, `test_cleanup_after_max_steps`, `test_closed_assignment_cannot_target_replacement` and `test_cycle_stop_settles_children_before_cleanup`. Include timeouts during tool work, empty final report, Stop during a receive drain, disposal and a terminal projection failure after the Hub write. Cancel the abort request after quiescence and before the reset. Make the reset raise `SessionBusyError` and, separately, `AgentToolConfigurationError`. Drive the Cycle case through `CycleExecutor._execute_message` with a real runner and a gated child, then call `CycleExecutor.stop` while the manager waits.

```python
assert aborted_ids == {old_child_request_id}
assert sibling_still_running and manager_received_abort
assert available_while_reset_blocked == available_before_abort
assert new_child_session is old_child_session
assert new_child_session.agent is not old_agent
assert report_ids.count(old_assignment_id) == 1
assert not owned_workers_alive and not leaked_scopes
assert (reset_count, released_slots) == (1, 1)  # abort request cancelled
assert redispatch.status == "child_busy"  # quarantined after a failed reset
assert cleanup_done_after_child_settled and "agent_mailbox_message" not in llm_done_text
```

- [ ] Run `.sglang/bin/python -m pytest -q tests/test_agent_mailbox_runtime.py tests/test_manager_agent_dispatch.py tests/test_agent_stop_api.py`. Expect missing cleanup coordination. Ensure every test gate has a teardown release.
- [ ] In `abort_child_agent_run` (`agent_runner.py:4878–4929`) validate expected dispatch and call IDs before touching the endpoint. Close only that assignment's input, mark it explicitly aborted and signal its waiter. Target the child's requests, scopes, MCP and local background work. Then await the settlement owner's result through `asyncio.shield` and return the existing response shapes. Retain the existing reason and terminal retry helpers. The retry entry at `:4901–4910` now serves a quarantined run: it retries the reset under the same checks and lifts the quarantine on success. A stale abort returns the current superseded response without affecting the newer worker.
- [ ] Keep the following order for explicit child cancellation, all inside the settlement owner. First quiesce child execution scopes. Next record the Hub terminal, release its producer and set `terminal_event`. Then reset the child model under the existing identity checks (`:4918–4927`, `_reset_child_model_context` at `:4938`). Finally settle the assignment and return its slot in one protected step. Run the reset on the supervisor thread, never on the child inference worker. The owner never waits for the abort request, so cancelling or disconnecting that request cannot skip the reset or strand the slot. On reset failure record it in the single terminal result, quarantine the context so redispatch returns `child_busy`, release the slot and let parent shutdown finish. Update direct abort fixtures that expect the request itself to reset, keeping their observable results.
- [ ] For normal success, timeout and failure, reconcile durable terminal state and quiescence before settling once. Preserve structured errors, full reports, prior child memory on ordinary reuse and exact sender IDs. Keep cancellation during cleanup from publishing a second outcome. Workers may enqueue immutable results but may never mutate manager memory or orchestration progress.
- [ ] Connect `abort_session`, `_dispose_session_pinned` and run-level exception, generator-close and budget paths to the close operation. `CycleExecutor.stop` reaches it through `abort_session`, Answer-now through `check_answer_now` and `AgentRunner.shutdown` through disposal. After setting their flags, `abort_session`, `_dispose_session_pinned` and `abort_child_agent_run` call `wake()` on the affected run's inbox. T3's bounded re-check covers the remaining sources. Close admission and wake waiters before taking an ownership snapshot. Cover reserved slots with no child object yet. Recheck closure before the start gate opens. Cancel only owned work, join outside locks, finalize committed work, drain terminal data without inference, then restore bindings. Ensure the `_run_basic_sync` executor worker cannot outlive its released scope on cancellation. Preserve worker-owned `finish_run` in streaming.
- [ ] Rerun the command with `tests/test_async_long_timeout_tools.py tests/test_agent_mcp_integration.py tests/test_cycle_executor.py tests/test_cycle_recovery.py tests/test_cycle_agent_step_visibility.py` appended. Require no leaked registrations, no abort-all and no extra LLM step after cancellation. Exercise the existing timeout and repeated-cancellation cases.

## Task 9 — Publish point-to-point timeline records (A2, A8–A11)

**Files:** Modify `backend/agent/agent_runner.py`, `backend/agent/agent_messages.py`, `tests/test_agent_session_recovery_api.py`, `tests/test_agent_mailbox_runtime.py` and `tests/test_cycle_agent_step_visibility.py`. Verify against `backend/session_hub_runtime.py`, `tests/test_agent_session_hub.py` and the Cycle forwarding at `backend/cycle/executor.py:740–759`.

**Interfaces:** `message_timeline_event(envelope: Envelope, *, delivery_state: str, child_run_id: str, child_name: str, orchestration_id: str) -> dict[str, object]` returns the nested event below. The example is the record the manager transcript writes after committing a question. Use the original dispatch orchestration for correlation. Keep the outer transport unchanged.

```json
{
  "type": "timeline_event",
  "event": {
    "kind": "agent_message", "source": "basic_agent",
    "message_id": "m8", "mailbox_seq": 8, "assignment_id": "job-2",
    "dispatch_id": "d1", "call_id": "c2", "orchestration_id": "o1",
    "child_run_id": "child-session-id", "child_name": "reader-b",
    "direction": "child_to_manager", "message_kind": "question",
    "delivery_state": "delivered",
    "text": "Should I verify the legacy protocol too?"
  }
}
```

- [ ] Add `test_message_hub_visibility_and_replay`, `test_reused_call_ids_do_not_retarget_events` and `test_child_transcript_shows_only_committed_downlink`. Use a real accepted producer, detach one subscriber, then replay and follow live events. Drive handling through `SessionProducerPublisher.accept/publish/finish` and the child Hub separately. Exercise a second assignment with the same child session and call ID. Queue one instruction, then let the child time out before its next boundary. Assert that Cycle forwards `agent_message` only when agent steps are shown.

```python
assert manager_message_ids.count("m8") == child_b_message_ids.count("m8") == 1
assert "m8" not in child_a_message_ids
assert publish_count_after_replay == publish_count_before_replay
assert final_content == ["manager-only-answer"]
assert replayed_dispatch_ids == live_dispatch_ids
assert manager_states == {"m7": "delivered", "m8": "delivered", "m9": "delivery_failed"}
assert "m9" not in child_b_message_ids
```

- [ ] Run `.sglang/bin/python -m pytest -q tests/test_agent_session_recovery_api.py tests/test_agent_mailbox_runtime.py tests/test_agent_session_hub.py`. Expect the new timeline assertions to fail.
- [ ] Publish by delivery state. The sender writes one `queued` record into its own transcript right after a `queued` receipt. The recipient writes one `delivered` record into its own transcript only after `_commit_ready_items` appends and acknowledges the message. The manager card also advances its own downlink to `delivered` when the child commits it. It advances it to `delivery_failed`, with the original message IDs and reason, when the manager commits the matching notification. Never append to a child Hub after its terminal record has released the producer. Include optional `reply_to` and no authority tokens. Use `manager_to_child` for downlink. No record claims that the model has read or acted on a message. Terminal reports continue via `manager_child_agent_update` and existing child terminal records. Attach assignment and orchestration IDs to each child update and assignment anchor. Preserve the existing 500-character manager preview and the full history body.
- [ ] Publish child-side records from the child's own thread, so they precede its terminal record. Publish manager-side records through `_append_manager_dispatch_timeline_event`, whose sink hand-off is thread-safe (`agent_runner.py:4470–4489`), and child records through the exact producer via `_record_child_agent_event` (`:4517`). Keep every publication outside the mailbox lock. Manager-side records may arrive in any order relative to that child's terminal update, and T10 merges them order-independently. Choose one path into each Hub, avoiding a second append from the child stream. Never copy mailbox sequence into Hub `seq` or `event_sequence`. Reconcile partially successful writes by exact ID and state. A failed UI projection cannot re-execute a call, change delivery or strand the run.
- [ ] Keep `_extract_sync_steps` and streaming event conversion semantically aligned. Avoid duplicating raw message bodies in tool previews, thought bubbles, final content or Cycle `llm_chunk` and `llm_done` text. Rerun the command. Require at most one record per participant and state, gap-free replay and no new work after detach.

## Task 10 — Render the same conversation live and on replay (A4, A9, A11)

**Files:** Under `frontend/src/`, modify `lib/timeline-projection.ts`, `lib/message-types.ts`, `lib/text-agent-session-handlers.ts`, `lib/child-agent-transcript.ts`, `components/ManagerParallelDispatchCard.tsx` and `app/agent/child/[childRunId]/page.tsx`. Add `lib/child-agent-transcript.test.mts`. Extend `lib/timeline-projection.test.mts`, `lib/text-agent-session-handlers.test.mts`, `components/conversation/conversation-presentation.test.mts`, `lib/conversation/conversation-routes.test.mts` and `lib/cycle-page.test.mts`. Verify `lib/cycle-agent-projection.ts`, which hands visible Cycle `timeline_event` payloads to the same session handlers.

**Interfaces:** Add the `agent_message` variant to `TimelineProjection`. Define `AgentMessageView` with `messageId, assignmentId, dispatchId, callId, childRunId, orchestrationId, direction, messageKind, deliveryState, text, mailboxSeq` and optional `replyTo`. Add optional `messages: AgentMessageView[]` and identity fields to `ManagerParallelChildView` and `ChildTranscriptTurn`. Implement `mergeAgentMessage(message: Message, item: AgentMessageView): Message`.

- [ ] Add Node tests named `agent mail merges once per assignment`, `old call ID cannot hijack a new card`, `child replay keeps turns isolated`, `text and vision routes resume a live mailbox` and `cycle agent mail stays out of final content`. Feed the T9 example, its duplicate, an out-of-order pending update, a `delivered` update that precedes its `queued` record, a second assignment and a legacy event with no new fields. Use the existing `routeHarness` and component renderer.

```typescript
assert.deepEqual(first.messages?.map(m => m.messageId), ["m8"]);
assert.equal(first.messages?.[0].deliveryState, "delivered");
assert.equal(second.messages?.length ?? 0, 0);
assert.equal(first.status, "completed");
assert.deepEqual(replayed, live);
assert.equal(assistant.content, "manager-only-answer");
```

- [ ] From `frontend/` run the following command. Expect missing projections or merges on the new fixtures.

```bash
node --experimental-strip-types --test src/lib/timeline-projection.test.mts src/lib/text-agent-session-handlers.test.mts src/lib/child-agent-transcript.test.mts src/components/conversation/conversation-presentation.test.mts src/lib/conversation/conversation-routes.test.mts src/lib/cycle-page.test.mts
```

- [ ] Validate the nested T9 payload in `projectTimelineEvent`. Ignore malformed records. Keep Hub event order across opposite directions because mailbox sequences are recipient-local. In `onTimelineEvent` target the owning execution bubble and merge by dispatch, call and assignment. Buffer a message that precedes its card within that bubble only. Deduplicate by ID and retain messages when merging status. Do not regress a terminal status on a stale update. Create a message entry from whichever record arrives first, and only advance `deliveryState` from `queued` to `delivered` or `delivery_failed`.
- [ ] In `getManagerDispatchesAfterOrchestrationStep` require matching orchestration IDs when available. Retain call-based fallback for old journals. Keep `mergeOrchestrationProgress` routing by plan ID. For the child detail, `applyChildTranscriptEvent` must select the matching assignment rather than blindly updating the last turn. Ignore stale or truncated foreign records. Preserve the existing abort link and expected dispatch/call IDs.
- [ ] Render a collapsible message list with sender, kind, body and optional reply reference in the existing manager card and matching child turn. Use plain React text and existing styling. Do not add a composer, peer directory, duplicate result block or new subscription. Preserve old transcripts and empty states.
- [ ] Rerun the Node command, `node --experimental-strip-types --test src/components/AgentStepDisplay.test.mts` and `npm run type-check`. Require zero failures and no type errors. Verify Text and Vision Agent recovery, unchanged Chat, Stop, Clear, retry and detach, and a Cycle run with agent steps shown and hidden.

## Task 11 — End-to-end proof and terminology migration (A1–A12)

**Files:** Extend `tests/test_agent_mailbox_runtime.py`, `tests/test_native_execution_regressions.py` and `tests/test_multi_agent_config.py`. Update `README.md`, `README.en.md`, `AGENTS.md` sections 3.3 and 5.1, and `docs/specs/tool-feedback-omission.md`. Sweep the active code, prompts, configuration and tests listed above.

**Interfaces:** Exercise only the normal public agent entry points, normal tool wrappers and existing session clients. No new product API.

- [ ] Add `test_two_way_manager_child_round_trip` with the SPEC section 1 scenario. Build sessions from the existing async-tool test setup. Use scripted model responses keyed by the actual calling session and record outgoing requests. Run real manager and child loops. Gate external I/O only. Hold the reply until B makes its next request and hold B’s last response until C has been delivered. Parameterize `legacy_text` and `qwen35-native`, synchronous, streaming and Cycle entry, and mocked SGLang and vLLM transports. Compare canonical messages and tool schemas within a protocol, excluding provider-specific transport encodings.

```python
assert events.index("B-question") < events.index("B-continued") < events.index("manager-reply")
assert events.index("A-delivered") < events.index("C-started") < events.index("B-released")
assert result_order == ["reader-a", "reader-c", "reader-b"]
assert final_capacity == (0, 3)
assert len(public_answers) == 1
assert all(count == 1 for count in delivery_counts.values())
```

- [ ] Run `.sglang/bin/python -m pytest -q tests/test_agent_mailbox_runtime.py -k round_trip`. Confirm the new contract detects a held B gate or stale address by controlling the fixture ordering. Correct any integration fault at its owning task. Do not weaken ordering assertions or infer delivery from UI timing.
- [ ] Replace obsolete aggregation language with “Agent Mailbox”, “dispatch receipt” and “child report” in current documentation, prompts, identifiers, comments, fixtures and assertions. Update AGENTS guidance on explicit final submission, cross-step concurrency, error retention, message isolation and omission. Keep historical plans, historical specs and stored transcripts intact. Use the migration query below from the repository root. Expect no matches in these active paths. Do not add a test that embeds the old vocabulary there.

```bash
rg -ni 'blackboard|shared results: see tool response|last_dispatch_id|\x{9ED1}\x{677F}' backend config tests frontend/src AGENTS.md README.md README.en.md docs/specs/tool-feedback-omission.md
```

- [ ] Run the complete focused backend regression set from the repository root and the T10 verification commands from `frontend/`. Require zero failures. Investigate skips individually. Distinguish mocked provider parity from any live hardware verification.

```bash
.sglang/bin/python -m pytest -q \
  tests/test_agent_operation_config.py tests/test_agent_mailbox.py tests/test_run_inbox.py \
  tests/test_agent_message_history.py tests/test_agent_mailbox_runtime.py \
  tests/test_manager_agent_dispatch.py tests/test_async_long_timeout_tools.py tests/test_orchestrator.py \
  tests/test_agent_child_capabilities.py tests/test_agent_mcp_integration.py tests/test_agent_stop_api.py \
  tests/test_agent_session_hub.py tests/test_agent_session_recovery_api.py tests/test_agent_session_context.py \
  tests/test_agent_tool_configuration.py tests/test_agent_tool_runtime_integrity.py tests/test_multi_agent_config.py \
  tests/test_running_linux_gui_skill.py tests/test_text_tool_protocol.py tests/test_native_execution_regressions.py tests/test_native_prompt_completeness.py \
  tests/test_native_tool_prompt_audit.py tests/test_native_agent_memory.py tests/test_native_transport_boundaries.py \
  tests/test_native_compact_committed_tail.py tests/test_tool_feedback_omission.py tests/test_agent_turn_context.py \
  tests/test_compact_orchestrator_cache_first.py tests/test_compact_prompt_control.py tests/test_qwen_native_template.py \
  tests/test_cycle_executor.py tests/test_cycle_recovery.py tests/test_cycle_agent_step_visibility.py tests/test_cycle_tool_configuration.py
```

- [ ] Repeat the gated race suite in fresh processes. Release every gate in teardown and fail on leaked workers, duplicate results or an unfinished producer. With access to the configured inference service, separately smoke-test one real Text Agent session and a Vision Agent session when enabled. Confirm the emitted schema, first independent manager action, one early report, an optional late reply, targeted child Abort and one manager answer. Report any untested hardware path explicitly.

```bash
for attempt in 1 2 3 4 5; do
  .sglang/bin/python -m pytest -q tests/test_run_inbox.py tests/test_agent_mailbox.py tests/test_agent_mailbox_runtime.py || exit 1
done
```

## Completion checklist

| SPEC acceptance | Evidence required |
| --- | --- |
| A1–A2 | T4–T6 and T11 show manager progress before slow-child release, ordered receipts and separate deliveries |
| A3–A4 | T2, T7 and T8 show non-blocking questions, both finalization races and no delivery to a replacement |
| A5–A6 | T3, T6 and T8 show wake from either source and from flag-only stops, zero idle inference and one guarded final answer |
| A7–A8 | T1, T2, T4, T6 and T7 show exact capacity, `child_busy` for unsettled shells, validated addresses, quota handling, role isolation and fail-fast prompt rendering |
| A9 | T4 and T8 show cleanup, cancellation, owner-side reset, quarantine, Cycle stop and reuse under fault injection |
| A10 | T5 and T11 show paired protocol history, compact with its mailbox exclusion, omission and provider parity |
| A11 | T9–T10 show live/replay equivalence, delivery states and correctly placed cards on both routes and in Cycle |
| A12 | T7 and T11 show consistent operational vocabulary and removal of the aggregate code path |

All checkboxes are prospective. A completed implementation must report which tests ran, which service paths were exercised and any remaining limits.
