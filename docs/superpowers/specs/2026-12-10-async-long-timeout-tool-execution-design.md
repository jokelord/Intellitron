# Async Two-Phase Execution for Long-Timeout Tool Calls

**Date:** 2026-12-10
**Status:** Approved by user

## 1. Intent & Why

When an execution agent (`manager_agent` or `basic_agent`, including child `basic_agent` workers) invokes a long-running tool with a large timeout (for example `exec_command` downloading Python dependencies or running a long build with `timeout >= 120s`), blocking the entire Agent loop until completion prevents the model from reasoning further or running other independent tools in the meantime.

This feature introduces a configurable threshold (`timeout >= 120s` by default, configured via YAML) above which eligible tool calls switch to **asynchronous two-phase delivery**:

1. **Phase 1 (Immediate background acknowledgement):** Immediately return a tool receipt telling the model the tool is running in the background and that it may continue reasoning, invoke other independent tools, or pause without calling a tool to wait.
2. **Phase 2 (Deferred full observation):** Once the background execution finishes (succeeds, fails, or hits its configured timeout), automatically deliver the complete verbatim tool observation back to the model and wake the Agent loop if it was waiting.

Calls with effective `timeout < threshold` (including omitted `timeout` using default shorter values) remain strictly synchronous and single-phase.

## 2. Scope, Non-Goals & Constraints

### In Scope
- YAML-configured toggle and threshold under `agent.async_tool_execution` in `config/config-agent-operation.yaml` (no hardcoded `120s`).
- Generic eligibility in `SmartToolCallingAgent` for execution profiles (`require_explicit_final_answer=True`: `manager_agent`, `basic_agent`) on business tools declaring a `timeout` parameter (`exec_command`, `web_search`, `web_fetch`), excluding stateful `vision_desktop` commands, `final_answer`, `dispatching_parallel_agent`, and MCP gateways.
- Synchronous preflight validation before background detachment (security policies, capability/session binding, timeout bounds, URL validation) so invalid/denied calls fail immediately synchronously.
- Per-run `AsyncToolManager` for thread-safe background submission, completion queuing, wait/wake on pause-without-tool-call, and full process-group termination + thread join on Stop/abort/exit.
- Canonical `AsyncToolResultStep` memory step, preserving append-only prefix cache, Compact compatibility, Stop rollback, `tool_feedback_omission`, SSE streaming (`agent_step` `observation`), and `run_sync` extraction.
- Premature `final_answer` interception (Scheme A) while any background tool is still running or has undelivered completions.
- Prompt updates for `manager_agent`, `basic_agent`, `exec_command` module, legacy compatibility JSON, and Compact internal-message exclusion.

### Non-Goals
- Async shared blackboard for `dispatching_parallel_agent` sub-agents (deferred to a future phase).
- Cross-turn background job detachment (all background jobs belong strictly to one `run_scope_id` and are aborted + reaped before `finish_run`).
- New custom frontend card components (reuse existing `agent_step` `observation` rendering and Session Hub 15s SSE heartbeats).
- Any `coordinator_1` or `coordinator_2` behavior changes.

### Hard Constraints
- **Prefix cache & multi-backend protocol parity (`AGENTS.md §3.1`):** Append-only canonical history. Every `assistant.tool_calls` must remain paired 1:1 with immediate `role="tool"` responses matching `tool_call_id` (valid across SGLang Qwen4 `encoding_qwen4`, `qwen-native-cache-stable.jinja`, vLLM/OpenAI, and `_append_native_compact_committed_tail`).
- **Process cleanup (`AGENTS.md §5.2`, `§6.5`):** On Stop, error, `max_steps`, or disposal, abort all running background tools (killing process groups via `ProcessSupervisor`) and join all background threads before releasing `run_scope_id`.
- **Prompt/schema symmetry:** Never mention unselected `BUSINESS_TOOL_NAMES` outside guarded/module sections; never hardcode `120` in templates (inject configured threshold via template variable).

## 3. Approaches Considered

| Approach | Description | Tradeoffs | Decision |
| --- | --- | --- | --- |
| **A: Standard `tool` → `user` (Selected)** | Message 1 is immediate `role="tool"` (`tool_call_id` paired 1:1); Message 2 is appended later via `AsyncToolResultStep` as `role="user"` wrapped in `<background_tool_result ...>` (`MessageRole.TOOL_RESPONSE` in `legacy_text`). | 100% compliant with OpenAI/vLLM/SGLang, Qwen4 training distribution, Compact tail validator, mixed parallel turns, and append-only prefix cache. Requires marking `<background_tool_result>` as system-delivered in prompts & Compact exclusion. | **Selected** |
| **B: Role Swap (`user` → `tool`)** | Message 1 as `role="user"`, Message 2 later as delayed `role="tool"` with original `tool_call_id`. | Breaks `_append_native_compact_committed_tail` (fail-closed), violates OpenAI/vLLM strict pairing (HTTP 400), out-of-distribution for Qwen4 (`<tool_call>` followed by `user`), breaks mixed sync+async turns and Qwen4 `_reorder_tool_results` (since `encoding_qwen4` does not render `tool_call_id`). | Rejected |

## 4. Detailed Architecture

### 4.1 Configuration (`config/config-agent-operation.yaml` & `backend/config.py`)
Add under `agent:`:
```yaml
async_tool_execution:
  enabled: true
  timeout_threshold_seconds: 120
```
Model with `AsyncToolExecutionConfig(enabled: bool = True, timeout_threshold_seconds: float = 120.0)` on `AgentConfig`, validated in `ConfigLoader` (`enabled` must be `bool`, `timeout_threshold_seconds` must be finite positive `int | float`, not `bool`).

### 4.2 Eligibility & Synchronous Preflight
A tool call `(tool_name, arguments)` enters async mode iff ALL hold:
1. `agent._async_tool_enabled` is `True`, `agent._require_explicit_final_answer` is `True`, and an active per-run `AsyncToolManager` is attached (`_run_stream`).
2. `tool_name` is in `agent.tools`, is not `final_answer` / `dispatching_parallel_agent` / `MCPGatewayTool`, and `"timeout"` is in `tool.inputs`.
3. For `exec_command`, `command` does not match `_looks_like_vision_desktop_command(command)`.
4. Effective `timeout` is resolved (explicit numeric `arguments["timeout"]`; if `None`/omitted, resolved from runtime `exec_timeout` for `exec_command` or schema `default` for other tools; non-numeric/bool/non-finite/non-positive values fall through to normal sync error handling) and `effective_timeout >= threshold`.
5. Synchronous preflight passes:
   - `exec_command`: extract `_prepare_exec_command(...)` in `backend/tools/sys_ops.py` and expose `preflight_exec_command(...) -> str | None` (runs internal-override check, capability/session check, Playwright skill session check, abort check, legacy browser rejection, timeout upper-bound check, `CommandPolicy`, and `EnvironmentBuilder`). If an error string is returned, return it synchronously without spawning a background job.
   - `web_fetch`: validate `_validate_fetch_url(url)` synchronously; if invalid, let normal sync call return the error immediately.

### 4.3 `backend/agent/async_tool_manager.py`
Dedicated module owning:
- `AsyncToolResultStep(MemoryStep)`: canonical memory step with `job_id`, `call_id`, `tool_name`, `status` (`completed | timeout | failed | aborted`), `elapsed_seconds`, `timeout_seconds`, `raw_observation`, `content`, `timing`. Implements `to_messages()`.
- `AsyncToolJob`: metadata & execution state for one submitted background job (`bg_1`, `bg_2`, ...).
- `AsyncToolManager`:
  - Per-run lifecycle bound to `(session_id, abort_scope_id)` (plus local fallback abort scope when invoked outside `AgentSession` in unit tests).
  - `submit(...) -> AsyncToolJob`: spawns a daemon worker thread executing `tool.forward(**arguments)` inside `current_session_context` and `current_tool_call_context`, captures result/exception, classifies terminal `status` (`completed`, `timeout`, `failed`, `aborted`), pushes onto thread-safe completion queue, and notifies `threading.Condition`.
  - `has_running_jobs() -> bool`, `has_undelivered_completions() -> bool`, `running_jobs_snapshot() -> list[AsyncToolJob]`.
  - `drain_completed() -> list[AsyncToolJob]`: non-blocking drain in completion order.
  - `wait_for_next_completion(check_abort: Callable[[], bool], poll_interval: float = 0.1) -> list[AsyncToolJob]`: blocks on condition variable until at least one job completes, all jobs finish, or `check_abort()` returns `True`.
  - `cancel_and_join(join_timeout: float | None = None) -> None`: sets cancel flag, aborts the bound `abort_scope_id` (only if jobs are still running so normal runs don't taint scopes), and joins every spawned worker thread before returning.
- Formatters:
  - `format_async_started_message(job) -> str` (Message 1 — immediate `role="tool"` receipt).
  - `format_async_completed_message(job) -> str` (Message 2 — `<background_tool_result ...>` system observation containing the complete verbatim `raw_observation`).
  - `format_final_answer_blocked_message(running_jobs, pending_completed_count) -> str` (Scheme A interception message).

### 4.4 Agent Loop Integration (`backend/agent/agent_runner.py`)
- **`_run_stream`**:
  - Instantiates `AsyncToolManager` for the run when enabled, attaches `self._active_async_tool_manager`, and cleans up with `cancel_and_join()` in `finally:`.
  - After each `ActionStep` is finalized, appended, and yielded (when `not returned_final_answer` and not aborted):
    1. Drains any newly completed background jobs via `drain_completed()`, appends an `AsyncToolResultStep` for each to `self.memory.steps`, and yields it.
    2. If `action_step._paused_without_tool_call` is `True`:
       - If completions were just drained in (1), clear `paused_without_tool_call` and continue to the next LLM step immediately.
       - Else if `async_manager.has_running_jobs()`, block in `wait_for_next_completion(check_abort=...)`; on completion, append & yield the resulting `AsyncToolResultStep`(s), clear `paused_without_tool_call`, and continue to the next LLM step; on abort, set `self.interrupt_switch = True` and break.
       - Else (no active background jobs), keep `paused_without_tool_call = True` and end the turn normally at the last thinking step.
- **`process_tool_calls`**:
  - **`final_answer` interception (Scheme A):** When `final_answer` is called while `async_manager.has_running_jobs()` or `async_manager.has_undelivered_completions()`, do NOT finalize. Record `memory_step.tool_calls`, store `format_final_answer_blocked_message(...)` as failed tool feedback (`_tool_feedback_contains_unsuccessful_result = True`, `CanonicalToolResult(..., status="failed")`), and yield `ToolOutput(..., is_final_answer=False)`.
  - **Single-tool async:** If eligible and preflight passes, submit to `async_manager`, emit `MemoryToolCall` + `ToolOutput(is_final_answer=False, observation=msg1)`, and populate `canonical_tool_results`.
  - **Multi-tool mixed stage:** For each call in `executable_calls`, eligible calls passing preflight are submitted immediately to `async_manager` (producing immediate `ToolResult(..., status="completed", output=msg1)` and `orchestration_update`), while remaining sync calls execute via `self.orchestrator.execute(...)` without blocking on async calls; results are merged in model call order.
- **Serialization, Streaming, Rollback, Compact & Omission**:
  - `write_memory_to_messages()`: serialize `AsyncToolResultStep` as `Message(role="user", content=projected)` in `qwen35-native` and `ChatMessage(role=MessageRole.TOOL_RESPONSE, content=[{"type": "text", "text": f"Observation:\n{projected}"}])` in `legacy_text`.
  - `_run_basic_stream()`: on `AsyncToolResultStep`, flush pending streamed thought and enqueue `{"type": "agent_step", "step_type": "observation", "name": step_output.tool_name, "content": step_output.content, "display_slot": "after_body"}`. On `SmolToolOutput`, suppress observation only when `is_final_answer` is `True` (so intercepted `final_answer` feedback IS visible).
  - `AgentSession.rollback_run_state()`: preserve `AsyncToolResultStep` as completed canonical history.
  - `_session_memory_to_messages()` (legacy fallback), `_emit_memory_steps()`, and `_extract_sync_steps()`: include `AsyncToolResultStep`.
  - `backend/agent/tool_feedback_omission.py`: add `projected_async_result_content(step)` and allow omitting oversized completed `AsyncToolResultStep` text at the next ordinary user admission (retaining failed/timeout/aborted results).

### 4.5 Prompts (`config/config-agent-prompts.yaml`, `config/compatibility/legacy-agent-prompts.json`)
- Pass `async_tool_enabled` and formatted `async_tool_timeout_threshold_seconds` into `initialize_system_prompt()` template variables.
- Document two-phase async execution when `async_tool_enabled` is true in `manager_agent`, `basic_agent`, `business_tool_modules.exec_command.prompt`, and legacy compatibility templates:
  - Tools with `timeout >= {{ async_tool_timeout_threshold_seconds }}s` run asynchronously in the background with 2 deliveries (immediate start receipt + deferred `<background_tool_result>` full observation).
  - While running, the agent may continue reasoning, invoke other independent tools, or pause without calling any tool to wait (the turn stays alive).
  - Do not call `final_answer` while a background task is still running (premature `final_answer` will be intercepted).
- Update `compaction.compact_user_instruction` and `compaction.compact_control_user_instruction` so `<background_tool_result>` system notifications are never misclassified as human user requests in Section 6 ("All user messages").
