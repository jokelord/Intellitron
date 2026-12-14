# Async Two-Phase Long-Timeout Tool Execution Implementation Plan

> **Workflow note:** Feature code (Tasks 1–5) may be delegated to a coding subagent (communicating in English, reusing one subagent across sequential tasks per `AGENTS.md §1.2`). All code review, test authoring, test execution, debugging, and final verification (Task 6) are owned exclusively by the main agent. Do **not** run any `git` commands without explicit user permission (`AGENTS.md §1.1`).

**Goal:** Enable two-phase asynchronous background execution for Agent tool calls whose effective timeout is `>=` the YAML-configured threshold (default `120s`), allowing the local LLM to continue reasoning, call other tools, or wait while paused, and automatically delivering the full observation on completion or timeout.

**Architecture:** A new `backend/agent/async_tool_manager.py` module manages per-run background worker threads, completion queuing, condition-variable waiting, abort/reap cleanup, and a canonical `AsyncToolResultStep` memory step. `SmartToolCallingAgent` intercepts eligible long-timeout tool calls after synchronous security/argument preflight, immediately returns Message 1 as a paired `role="tool"` receipt, intercepts premature `final_answer` calls (Scheme A), keeps the loop alive when paused while background jobs are running, and appends Message 2 (`AsyncToolResultStep` → `role="user"` in `qwen35-native`, `MessageRole.TOOL_RESPONSE` in `legacy_text`) when jobs complete or time out.

**Tech Stack:** Python 3.12 (`./.sglang/bin/python`), `smolagents`, FastAPI SSE / Session Hub, YAML (`config/config-agent-operation.yaml`, `config/config-agent-prompts.yaml`), `pytest`.

**Spec:** `docs/superpowers/specs/2026-12-10-async-long-timeout-tool-execution-design.md`

## Global Constraints

- Threshold must NOT be hardcoded; configured via `agent.async_tool_execution.enabled` (bool, default `true`) and `agent.async_tool_execution.timeout_threshold_seconds` (finite positive float, default `120`) in `config/config-agent-operation.yaml`.
- Strict role order: Message 1 is immediate `role="tool"` (1:1 `tool_call_id` paired), Message 2 is appended `role="user"` (`<background_tool_result ...>`) in `qwen35-native` and `MessageRole.TOOL_RESPONSE` in `legacy_text`. Never swap roles.
- Applies only when `agent._async_tool_enabled` and `agent._require_explicit_final_answer` are both `True` (`manager_agent`, `basic_agent`, including child `basic_agent` workers), and only to tools declaring `"timeout"` in `tool.inputs`, excluding `vision_desktop`, `final_answer`, `dispatching_parallel_agent`, and `MCPGatewayTool`.
- Premature `final_answer` while any background job is running or has undelivered completions MUST be intercepted (Scheme A) and NOT delivered to the user.
- On Stop/abort/error/`max_steps`/exit, ALL running background jobs must be aborted (process groups killed via `ProcessSupervisor`) and their worker threads joined BEFORE `session.finish_run(run_scope_id)`.
- Prompt/schema symmetry: never mention unselected `BUSINESS_TOOL_NAMES` outside guarded blocks or their own tool module; render threshold dynamically via Jinja variable `async_tool_timeout_threshold_seconds`.
- Do NOT modify packages inside `./.sglang`. Do NOT run `git` commands.

## Review Focus

1. **Invalid/blacklisted command or out-of-range timeout (`timeout=99999` or `rm -rf /` with `timeout=180`)**: Must fail synchronously during preflight and NEVER spawn a background job or return a "started in background" receipt.
2. **Stop/Abort while paused waiting OR during Step N+1 generation**: Must wake `wait_for_next_completion` promptly, kill the background subprocess group via `run_abort_manager` + `ProcessSupervisor`, join all background worker threads before `finish_run()`, and preserve any already-completed `AsyncToolResultStep` in `rollback_run_state()`.
3. **Mixed parallel turn (`exec_command(timeout=180)` + `read_file(...)`)**: `read_file` runs synchronously and returns immediately without waiting for the 180s command; `canonical_tool_results` preserves exact 1:1 `tool_call_id` order; Message 2 arrives later when `exec_command` finishes.
4. **Premature `final_answer` race (background job finishes just before or while `final_answer` is invoked)**: Blocked by Scheme A (`has_running_jobs() or has_undelivered_completions()`), observation IS emitted to SSE (since `is_final_answer=False`), undelivered completions are drained immediately after the step so the model sees them on the next turn.
5. **Compact & Prefix Cache invariant (`_append_native_compact_committed_tail`)**: Running native Compact after Step 1 (`tool` Msg 1) → Step 2 (thinking or another tool) → `AsyncToolResultStep` (`user` Msg 2) must pass `_append_native_compact_committed_tail()` with zero errors and keep prefix append-only.

---

### Task 1: YAML Configuration & `ConfigLoader` Plumbing

**Files:**
- Modify: `config/config-agent-operation.yaml` (under `agent:`)
- Modify: `backend/config.py` (add `AsyncToolExecutionConfig`, field on `AgentConfig`, parsing & validation in `ConfigLoader._parse_agent_config`)

**Interfaces:**
- Produces:
  - `backend.config.AsyncToolExecutionConfig(enabled: bool = True, timeout_threshold_seconds: float = 120.0)`
  - `AgentConfig.async_tool_execution: AsyncToolExecutionConfig`
  - YAML path: `agent.async_tool_execution.enabled`, `agent.async_tool_execution.timeout_threshold_seconds`

**Implementation Steps:**
- [ ] Add `async_tool_execution:` block (`enabled: true`, `timeout_threshold_seconds: 120`) with clear Chinese comments under `agent:` in `config/config-agent-operation.yaml` (right after `tool_feedback_omission:`).
- [ ] Add `@dataclass class AsyncToolExecutionConfig` in `backend/config.py` with `enabled: bool = True` and `timeout_threshold_seconds: float = 120.0` (with `__post_init__` validating bool `enabled` and finite positive `timeout_threshold_seconds`).
- [ ] Add `async_tool_execution: AsyncToolExecutionConfig = field(default_factory=AsyncToolExecutionConfig)` to `AgentConfig`.
- [ ] Parse and validate `agent.async_tool_execution` in `ConfigLoader` (mirroring `tool_feedback_omission` validation style: mapping check, strict `bool` check for `enabled`, reject `bool` / non-numeric / non-finite / `<= 0` for `timeout_threshold_seconds`).

---

### Task 2: Synchronous Preflight Validation for `exec_command`

**Files:**
- Modify: `backend/tools/sys_ops.py`

**Interfaces:**
- Produces:
  - `preflight_exec_command(command: str, timeout: float | None = None, check_abort: callable = None, session_id: str | None = None, runtime_config: CommandRuntimeConfig | None = None, capability: OperationCapability | None = None) -> str | None`
  - Internal `_PreparedExecCommand` dataclass and `_prepare_exec_command(...)` shared by both `exec_command()` and `preflight_exec_command()` so zero policy logic is duplicated.
  - Export `_looks_like_vision_desktop_command` (already defined in `sys_ops.py`).

**Implementation Steps:**
- [ ] Extract `_PreparedExecCommand` dataclass and `_prepare_exec_command(...)` from `exec_command()` covering: `PathPolicy.validate_session_id`, `require_capability("command")` + `"session"`, `_validate_playwright_skill_session`, `check_abort`, legacy browser CLI rejection, `runtime` + `resolved_timeout` range check (`0 < t <= max_exec_timeout_seconds`), `CommandPolicy` evaluation (`argv` or `restricted_shell`), and `EnvironmentBuilder` launch plan / shell compat env.
- [ ] Keep `vision_desktop` handled early in `exec_command()` before `_prepare_exec_command()` (unchanged semantics).
- [ ] Implement `preflight_exec_command(...) -> str | None`: returns the exact denial/error string if `_prepare_exec_command(...)` fails (or raises `EnvironmentBuildError` / `ValueError` / `Exception`), or `None` if valid and safe to run.
- [ ] Refactor `exec_command()` to call `_prepare_exec_command(...)` and then `_run_process` / `_run_shell_compat_process`, preserving all existing return strings and error behavior verbatim.

---

### Task 3: Async Tool Manager, Canonical Memory Step & Tool Feedback Omission

**Files:**
- Create: `backend/agent/async_tool_manager.py`
- Modify: `backend/agent/tool_feedback_omission.py`

**Interfaces:**
- Consumes:
  - `backend.agent.agent_runner` context managers/helpers (imported lazily inside worker thread to avoid circular imports): `current_session_context`, `current_tool_call_context`, `run_abort_manager`
  - `smolagents.memory.MemoryStep`, `smolagents.models.ChatMessage`, `smolagents.models.MessageRole`, `smolagents.monitoring.Timing`
- Produces:
  - `format_timeout_seconds(value: float) -> str` (e.g., `120.0 -> "120"`, `90.5 -> "90.5"`)
  - `AsyncToolJob` dataclass: `job_id: str`, `call_id: str`, `tool_name: str`, `arguments: dict[str, Any]`, `timeout_seconds: float`, `started_at: float`, `completed_at: float | None`, `status: str` (`running | completed | timeout | failed | aborted`), `raw_observation: str | None`, `error: str | None`
  - `AsyncToolResultStep(MemoryStep)` dataclass: `job_id: str`, `call_id: str`, `tool_name: str`, `status: str`, `elapsed_seconds: float`, `timeout_seconds: float`, `raw_observation: str`, `content: str`, `timing: Timing | None` with `to_messages(summary_mode: bool = False) -> list[ChatMessage]`
  - `format_async_started_message(job: AsyncToolJob) -> str`
  - `format_async_completed_message(job: AsyncToolJob) -> str`
  - `format_final_answer_blocked_message(running_jobs: Sequence[AsyncToolJob], pending_completed_count: int = 0) -> str`
  - `classify_async_tool_status(tool_name: str, raw_observation: str, *, raised_exception: Exception | None = None, aborted: bool = False) -> str`
  - `AsyncToolManager(session_id: str | None, abort_scope_id: str | None, *, fallback_abort_scope_factory=None)` with methods:
    - `submit(call_id: str, tool_name: str, tool_obj: Any, arguments: dict[str, Any], timeout_seconds: float, *, turn_dispatch_id: str | None = None) -> AsyncToolJob`
    - `has_running_jobs() -> bool`
    - `has_undelivered_completions() -> bool`
    - `running_jobs_snapshot() -> list[AsyncToolJob]`
    - `drain_completed() -> list[AsyncToolJob]`
    - `wait_for_next_completion(check_abort: Callable[[], bool], poll_interval: float = 0.1) -> list[AsyncToolJob]`
    - `cancel_and_join(join_timeout: float | None = None) -> None`
  - In `backend/agent/tool_feedback_omission.py`:
    - `projected_async_result_content(step) -> str`
    - Handle `AsyncToolResultStep` in `commit_historical_tool_feedback(session, settings)`: omit oversized (`len > threshold`) `status == "completed"` content into `_tool_feedback_content = PLACEHOLDER` while keeping failed/timeout/aborted results intact.

**Implementation Steps:**
- [ ] Create `backend/agent/async_tool_manager.py` with clean thread-safe locking (`threading.Lock` + `threading.Condition`), monotonic elapsed tracking, context propagation (`current_session_context`, `current_tool_call_context`), fallback abort scope creation when `abort_scope_id is None`, `cancel_and_join()` that aborts the active scope ONLY if jobs are still running and joins every worker thread, and cleans up any fallback scope.
- [ ] Ensure `format_async_started_message` clearly states `job_id`, `tool`, `call_id`, `timeout`, `status=running_in_background`, and instructs the model it can keep reasoning, call other independent tools, or pause without calling any tool to wait, and must not call `final_answer` prematurely.
- [ ] Ensure `format_async_completed_message` wraps the complete verbatim `raw_observation` in `<background_tool_result job_id="..." tool="..." call_id="..." status="..." elapsed="...s" timeout="...s">\n...\n</background_tool_result>` prefixed with an explicit note that this is an automatic system-delivered background tool observation (not a new user message).
- [ ] Update `backend/agent/tool_feedback_omission.py` with `projected_async_result_content` and `AsyncToolResultStep` omission support.

---

### Task 4: Integrate Async Execution into `SmartToolCallingAgent` & `AgentRunner`

**Files:**
- Modify: `backend/agent/agent_runner.py`

**Interfaces:**
- Consumes:
  - `AsyncToolExecutionConfig` from `backend.config`
  - `preflight_exec_command`, `_looks_like_vision_desktop_command` from `backend.tools.sys_ops`
  - `AsyncToolManager`, `AsyncToolResultStep`, `format_async_started_message`, `format_async_completed_message`, `format_final_answer_blocked_message`, `format_timeout_seconds` from `backend.agent.async_tool_manager`
  - `projected_async_result_content` from `backend.agent.tool_feedback_omission`
- Produces:
  - `SmartToolCallingAgent.__init__`: accepts `async_tool_enabled: bool = True` and `async_tool_timeout_threshold_seconds: float = 120.0`.
  - `SmartToolCallingAgent._resolve_async_tool_timeout(tool_name, tool_obj, arguments) -> float | None`
  - `SmartToolCallingAgent._preflight_async_tool_call(tool_name, tool_obj, arguments) -> str | None`
  - Updated `_run_stream()`, `process_tool_calls()`, `write_memory_to_messages()`, `initialize_system_prompt()`, `_run_basic_stream()`, `AgentSession.rollback_run_state()`, `_session_memory_to_messages()`, `_emit_memory_steps()`, `_extract_sync_steps()`, `_build_profile_agent()`.

**Implementation Steps:**
- [ ] Pass `async_tool_enabled` and `async_tool_timeout_threshold_seconds` from `self.config.agent.async_tool_execution` into `SmartToolCallingAgent(**kwargs)` inside `AgentRunner._build_profile_agent`.
- [ ] Expose `async_tool_enabled` and `async_tool_timeout_threshold_seconds` (formatted cleanly via `format_timeout_seconds`) in `SmartToolCallingAgent.initialize_system_prompt()` template variables.
- [ ] Add `_resolve_async_tool_timeout` and `_preflight_async_tool_call` helpers on `SmartToolCallingAgent`:
  - Check eligibility (`_async_tool_enabled`, `_require_explicit_final_answer`, `_active_async_tool_manager is not None`, tool in `self.tools`, not `MCPGatewayTool`, `"timeout"` in `tool.inputs`, not `vision_desktop`).
  - Resolve effective timeout (explicit numeric `arguments.get("timeout")`, or runtime `exec_timeout` for `exec_command`, or `tool.inputs["timeout"].get("default")` for other tools; clamp `web_search`/`web_fetch` to their effective ceiling `120` only when evaluating or keep raw `>= threshold` — note `min(val, 120) >= 120` iff `val >= 120` for threshold 120, and for lower thresholds like `threshold=5`, clamping preserves the real effective timeout!).
  - Return `None` if effective timeout `< self._async_tool_timeout_threshold_seconds` or invalid.
  - Run `_preflight_async_tool_call`: check `internal_overrides`, call `preflight_exec_command` for `exec_command` (using injected `session_id`/`capability`/`runtime_config`), call `_validate_fetch_url` for `web_fetch`. If preflight fails, return denial string synchronously (do NOT launch background job).
- [ ] Update `process_tool_calls`:
  - In `final_answer` branch: if `_active_async_tool_manager` has running jobs or undelivered completions, intercept (Scheme A): emit `memory_call`, set `memory_step.observations`, `_tool_feedback_contains_unsuccessful_result = True`, `canonical_tool_results = [CanonicalToolResult(call.id, "final_answer", blocked_msg, "failed")]`, yield `ToolOutput(id=call.id, output=blocked_msg, is_final_answer=False, observation=blocked_msg, tool_call=memory_call)`, and return.
  - In single-tool branch: if `_resolve_async_tool_timeout(...)` returns a qualifying timeout: run `_preflight_async_tool_call(...)`; if preflight returns an error string, record & yield that error synchronously; otherwise submit to `_active_async_tool_manager`, build Message 1, record `tool_calls` / `observations` / `canonical_tool_results`, yield `MemoryToolCall` + `ToolOutput(is_final_answer=False)`, and return.
  - In multi-tool branch: separate `executable_calls` into async-eligible (passing preflight) vs sync (plus preflight-failed async calls recorded as completed/failed results directly without blocking); submit async calls immediately (emitting `orchestration_update` running → completed with Message 1), execute remaining sync calls via `self.orchestrator.execute(...)`, merge all `ToolResult`s cleanly.
- [ ] Update `_run_stream`:
  - Create per-run `AsyncToolManager` when `self._async_tool_enabled and self._require_explicit_final_answer`, attach to `self._active_async_tool_manager`, and guarantee `cancel_and_join()` + reset to `None` in `finally:`.
  - After each step is finalized, appended, and yielded (when `not returned_final_answer` and not aborted):
    - Drain completed jobs via `drain_completed()`, append & yield an `AsyncToolResultStep` for each.
    - If `paused_without_tool_call`: if any jobs were just drained, clear `paused_without_tool_call` and continue loop; else if `has_running_jobs()`, call `wait_for_next_completion(check_abort=...)`, append & yield completed `AsyncToolResultStep`(s), clear `paused_without_tool_call`, and continue loop (or break cleanly on abort).
- [ ] Update `write_memory_to_messages`, `_run_basic_stream`, `AgentSession.rollback_run_state`, `_session_memory_to_messages`, `_emit_memory_steps`, and `_extract_sync_steps` to handle `AsyncToolResultStep` (and in `_run_basic_stream`, suppress `SmolToolOutput` observation only when `is_final_answer` is `True`).

---

### Task 5: Prompt Templates & Compact Exclusion Adaptation

**Files:**
- Modify: `config/config-agent-prompts.yaml`
- Modify: `config/compatibility/legacy-agent-prompts.json`

**Interfaces:**
- Consumes Jinja variables `async_tool_enabled` and `async_tool_timeout_threshold_seconds` rendered by `SmartToolCallingAgent.initialize_system_prompt()`.

**Implementation Steps:**
- [ ] In `config/config-agent-prompts.yaml`:
  - Add a concise `{% if async_tool_enabled %}` English rule block in `manager_agent.prompt_templates.system_prompt` and `basic_agent.prompt_templates.system_prompt` explaining two-phase background execution when calling a tool with `timeout >= {{ async_tool_timeout_threshold_seconds }}s` (immediate background start receipt -> continue reasoning / call other independent tools / pause without tool call to wait -> automatic `<background_tool_result>` full observation on completion or timeout; do NOT call `final_answer` while a background task is still running). Ensure NO unselected `BUSINESS_TOOL_NAMES` are mentioned in profile-level text!
  - Update `business_tool_modules.exec_command.prompt` to note that long-running commands with `timeout` at or above the async threshold run asynchronously in the background with two-stage feedback.
  - Update `compaction.compact_user_instruction` and `compaction.compact_control_user_instruction` `INTERNAL INSTRUCTION EXCLUSION` to also exclude `<background_tool_result>` system notifications from Section 6 ("All user messages") while preserving their factual tool outcomes in technical/problem-solving sections.
- [ ] Mirror the same `{% if async_tool_enabled %}` async guidance in `config/compatibility/legacy-agent-prompts.json` for `manager_agent` and `basic_agent` (respecting legacy prompt syntax).

---

### Task 6: Code Review, Comprehensive Tests & Full Verification (Main Agent Owned)

**Files:**
- Create: `tests/test_async_long_timeout_tools.py`

**Tests to Write & Verify:**
1. Config parsing & validation (`AsyncToolExecutionConfig` default 120s, custom YAML value, invalid bool/negative/zero/NaN rejection, real `config/config-agent-operation.yaml` load).
2. `preflight_exec_command`: blacklisted command, out-of-range timeout (`> max_exec_timeout_seconds`), missing capability, and `vision_desktop` exclusion — all fail synchronously or stay sync without spawning background jobs.
3. Short timeout (`timeout < threshold` or omitted default) runs strictly synchronously with single-phase observation (no `AsyncToolResultStep`).
4. Long timeout (`timeout >= threshold`, including exact boundary `== threshold` and custom threshold from config) returns immediate Message 1 (`role="tool"`), allows concurrent reasoning + another synchronous tool call in Step 2, and delivers Message 2 (`AsyncToolResultStep` → `role="user"` `<background_tool_result>`) before Step 3.
5. Pause-without-tool-call while background job is running: loop stays alive, blocks until completion, appends & yields `AsyncToolResultStep`, wakes up, and lets model deliver `final_answer`; once no background jobs remain, pause-without-tool-call still ends turn cleanly at last thinking step.
6. Background timeout case: subprocess exceeds its configured `timeout` (tested with small custom threshold e.g. `0.2s` / real `ProcessSupervisor` timeout) -> Message 2 arrives with `status="timeout"` and exact timeout observation text.
7. Mixed parallel turn (`exec_command` async + sync tool in same turn) and multiple concurrent async tools completing out of order.
8. Premature `final_answer` interception (Scheme A): both while job is running AND while a completion is queued/undelivered — `final_answer` is blocked (`is_final_answer=False`), SSE emits observation feedback, model waits/reads Message 2, then succeeds on subsequent `final_answer`.
9. Stop/Abort robustness: Stop triggered while paused waiting on a real long `exec_command` subprocess kills the process group, joins worker thread before `finish_run()`, leaves zero live child processes, and `rollback_run_state()` preserves earlier completed `AsyncToolResultStep`s.
10. Native `qwen35-native` & `legacy_text` serialization, `Qwen4ChatEncoder` rendering check, native Compact `_append_native_compact_committed_tail()` compatibility, `tool_feedback_omission` handling, SSE `_run_basic_stream` events, `run_sync` step extraction, and prompt rendering symmetry (no leaked unselected `BUSINESS_TOOL_NAMES`, dynamic threshold substitution).
11. Run `py_compile`, YAML/JSON load checks, new test suite, and existing agent/prompt/compact/sys_ops regression suites.
