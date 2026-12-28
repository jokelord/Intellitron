"""Per-run background execution manager for long-timeout Agent tool calls.

Manages two-phase asynchronous delivery:
- Phase 1 (immediate): returns a paired tool receipt (`role="tool"`) while the
  tool executes on a daemon worker thread bound to the run's abort scope.
- Phase 2 (deferred): appends an `AsyncToolResultStep` (`role="user"` in
  `qwen35-native`, `MessageRole.TOOL_RESPONSE` in `legacy_text`) once the
  background execution completes, times out, fails, or is aborted.
"""
from __future__ import annotations

import contextvars
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from smolagents.memory import MemoryStep
from smolagents.models import ChatMessage, MessageRole
from smolagents.monitoring import Timing

from backend.agent.orchestrator import OrchestrationProgress
from backend.agent.run_inbox import RunInbox, WAIT_POLL_SECONDS


_ABORTED_EXACT_MESSAGES = frozenset(
    {
        "命令已被用户中止",
        "搜索已被用户中止",
        "网页获取已被用户中止",
    }
)

_TIMEOUT_ERROR_PREFIXES = (
    "failed to fetch webpage:",
    "search failed:",
    "request timed out",
    "timed out",
    "timeout",
    "error:",
    "错误:",
)

_FAILURE_PREFIXES = (
    "命令被安全策略阻断",
    "操作被安全策略阻断",
    "命令执行异常:",
    "Failed to fetch webpage:",
    "Search failed:",
)


def format_timeout_seconds(value: float) -> str:
    """Format a timeout duration cleanly without trailing `.0` for integers."""
    numeric = float(value)
    if numeric.is_integer():
        return str(int(numeric))
    return f"{numeric:g}"


@dataclass
class AsyncToolJob:
    """Metadata and mutable lifecycle state for one background tool execution."""

    job_id: str
    call_id: str
    tool_name: str
    arguments: dict[str, Any]
    timeout_seconds: float
    started_at: float = field(default_factory=time.monotonic)
    wall_started_at: float = field(default_factory=time.time)
    completed_at: float | None = None
    wall_completed_at: float | None = None
    status: str = "running"  # running | completed | timeout | failed | aborted
    raw_observation: str | None = None
    error: str | None = None
    receipt_recorded: bool = False
    orchestration: OrchestrationProgress | None = None

    @property
    def elapsed_seconds(self) -> float:
        end = self.completed_at if self.completed_at is not None else time.monotonic()
        return max(0.0, float(end - self.started_at))


@dataclass
class AsyncToolResultStep(MemoryStep):
    """Canonical memory step carrying a deferred background tool observation."""

    job_id: str
    call_id: str
    tool_name: str
    status: str
    elapsed_seconds: float
    timeout_seconds: float
    raw_observation: str
    content: str
    timing: Timing | None = None

    def to_messages(self, summary_mode: bool = False) -> list[ChatMessage]:
        text = getattr(self, "_tool_feedback_content", self.content)
        return [
            ChatMessage(
                role=MessageRole.USER,
                content=[{"type": "text", "text": text}],
            )
        ]


def classify_async_tool_status(
    tool_name: str,
    raw_observation: str,
    *,
    raised_exception: Exception | None = None,
    aborted: bool = False,
) -> str:
    """Classify a finished background tool invocation into a canonical status."""
    del tool_name  # Reserved for future tool-specific heuristics.
    if aborted:
        return "aborted"
    if raised_exception is not None:
        if type(raised_exception).__name__ == "AbortError":
            return "aborted"
        if isinstance(raised_exception, TimeoutError):
            return "timeout"
        return "failed"

    stripped = (raw_observation or "").strip()
    if not stripped:
        return "completed"

    lower = stripped.lower()

    if stripped.startswith("命令执行超时"):
        return "timeout"
    if lower.startswith("timeouterror:"):
        return "timeout"
    if lower.startswith(_TIMEOUT_ERROR_PREFIXES) and (
        "request timed out" in lower or "timed out" in lower or "超时" in stripped
    ):
        return "timeout"

    if stripped in _ABORTED_EXACT_MESSAGES or stripped.endswith("已被用户中止"):
        return "aborted"

    if (
        stripped.startswith(_FAILURE_PREFIXES)
        or stripped.startswith("[退出码:")
        or "\n[退出码:" in stripped
    ):
        return "failed"

    return "completed"


def format_async_started_message(job: AsyncToolJob) -> str:
    """Format Message 1 (immediate `role="tool"` background start receipt)."""
    timeout_str = format_timeout_seconds(job.timeout_seconds)
    return (
        f"[Background Tool Started] job_id={job.job_id} | tool={job.tool_name} "
        f"| call_id={job.call_id} | timeout={timeout_str}s | status=running_in_background\n"
        f"The tool `{job.tool_name}` is now running asynchronously in the background.\n"
        "- You may continue internal reasoning, invoke other independent tools, or pause "
        "without calling any tool to wait; the turn stays alive while this background task runs.\n"
        "- Pausing with zero tool calls costs nothing: no process starts, no execution budget is "
        "spent, and no extra model call happens until the result is ready — it is strictly cheaper "
        "than calling anything else.\n"
        "- Do NOT issue a filler tool call just to kill time (e.g. `sleep N`, `ping -c N`, "
        "`timeout N true`, or a no-op `echo`). Those execute for real, burn wall-clock time and a "
        "full round trip, and add nothing over simply pausing.\n"
        "- When it finishes (or times out), the system will automatically deliver a "
        "`<background_tool_result ...>` notification containing the complete execution observation.\n"
        "- Do NOT call `final_answer` until you have received and reviewed the background completion result."
    )


def format_async_completed_message(job: AsyncToolJob) -> str:
    """Format Message 2 (deferred system notification carrying verbatim output)."""
    elapsed = job.elapsed_seconds
    timeout_str = format_timeout_seconds(job.timeout_seconds)
    raw_obs = "" if job.raw_observation is None else str(job.raw_observation)
    return (
        "[System Notification: Automatic background tool completion — not a new user request.]\n"
        f'<background_tool_result job_id="{job.job_id}" tool="{job.tool_name}" '
        f'call_id="{job.call_id}" status="{job.status}" '
        f'elapsed="{elapsed:.1f}s" timeout="{timeout_str}s">\n'
        f"{raw_obs}\n"
        "</background_tool_result>"
    )


def format_final_answer_blocked_message(
    running_jobs: Sequence[AsyncToolJob],
    pending_completed_count: int = 0,
) -> str:
    """Format the Scheme A feedback message when premature `final_answer` is intercepted."""
    lines = [
        "[final_answer blocked] Your `final_answer` was NOT delivered because background "
        "tool work is still active or has undelivered completion results."
    ]
    if running_jobs:
        lines.append("Running background job(s):")
        for job in running_jobs:
            timeout_str = format_timeout_seconds(job.timeout_seconds)
            lines.append(
                f"- job_id={job.job_id} | tool={job.tool_name} | call_id={job.call_id} "
                f"| elapsed={job.elapsed_seconds:.1f}s | timeout={timeout_str}s"
            )
    if pending_completed_count > 0:
        lines.append(
            f"Pending undelivered background result(s): {pending_completed_count} "
            "completed job(s) have not yet been delivered to you."
        )
    lines.append(
        "Review the upcoming `<background_tool_result>` notification(s), continue any other "
        "independent work, or pause without calling any tool to wait. Call `final_answer` "
        "only after all background tasks complete and you have reviewed their results."
    )
    return "\n".join(lines)


class AsyncToolManager:
    """Thread-safe per-run manager for asynchronous long-timeout tool executions."""

    def __init__(
        self,
        session_id: str | None = None,
        abort_scope_id: str | None = None,
        *,
        fallback_abort_scope_factory: Callable[[], str] | None = None,
        inbox: RunInbox | None = None,
    ) -> None:
        self._session_id = session_id
        self._abort_scope_id = abort_scope_id
        self._fallback_abort_scope_factory = fallback_abort_scope_factory
        self._fallback_abort_scope_id: str | None = None
        self._used_abort_scopes: set[str] = set()
        if abort_scope_id:
            self._used_abort_scopes.add(abort_scope_id)

        self._inbox = inbox if inbox is not None else RunInbox()
        self._owns_inbox = inbox is None
        self._lock = self._inbox.lock
        self._condition = self._inbox.condition
        self._job_counter = 0
        self._running_jobs: dict[str, AsyncToolJob] = {}
        self._threads: list[threading.Thread] = []
        self._cancelled = False

    @property
    def inbox(self) -> RunInbox:
        return self._inbox

    @property
    def abort_scope_id(self) -> str | None:
        with self._lock:
            return self._abort_scope_id or self._fallback_abort_scope_id

    def _ensure_fallback_abort_scope_locked(self) -> str:
        if self._fallback_abort_scope_id is None:
            if self._fallback_abort_scope_factory is not None:
                self._fallback_abort_scope_id = self._fallback_abort_scope_factory()
            else:
                self._fallback_abort_scope_id = f"async_tool_scope_{uuid.uuid4().hex}"
            self._used_abort_scopes.add(self._fallback_abort_scope_id)
        return self._fallback_abort_scope_id

    def submit(
        self,
        call_id: str,
        tool_name: str,
        tool_obj: Any,
        arguments: dict[str, Any],
        timeout_seconds: float,
        *,
        turn_dispatch_id: str | None = None,
    ) -> AsyncToolJob:
        """Submit an already-validated tool call for asynchronous background execution."""
        args_copy = dict(arguments)
        ctx = contextvars.copy_context()

        with self._lock:
            if self._cancelled:
                raise RuntimeError("AsyncToolManager has been cancelled")
            self._job_counter += 1
            job_id = f"bg_{self._job_counter}"
            effective_session_id = (
                self._session_id
                if self._session_id is not None
                else getattr(tool_obj, "_injected_session_id", None)
            )
            injected_scope_id = getattr(tool_obj, "_injected_abort_scope_id", None)
            if self._abort_scope_id:
                effective_scope_id = self._abort_scope_id
            elif injected_scope_id:
                effective_scope_id = injected_scope_id
                self._used_abort_scopes.add(injected_scope_id)
            else:
                effective_scope_id = self._ensure_fallback_abort_scope_locked()

            job = AsyncToolJob(
                job_id=job_id,
                call_id=call_id,
                tool_name=tool_name,
                arguments=args_copy,
                timeout_seconds=float(timeout_seconds),
                started_at=time.monotonic(),
                wall_started_at=time.time(),
            )

            def _worker() -> None:
                from backend.agent.agent_runner import (
                    current_session_context,
                    current_tool_call_context,
                    run_abort_manager,
                )

                raw_observation = ""
                error_text: str | None = None
                raised_exc: Exception | None = None
                aborted = False
                try:
                    if effective_session_id is not None or effective_scope_id is not None:
                        current_session_context.set(
                            effective_session_id, effective_scope_id
                        )
                    current_tool_call_context.set(call_id, turn_dispatch_id)

                    if effective_scope_id and run_abort_manager.is_aborted(
                        effective_scope_id
                    ):
                        aborted = True
                        raw_observation = f"{tool_name} 已被用户中止"
                    else:
                        if callable(getattr(tool_obj, "forward", None)):
                            result = tool_obj.forward(**args_copy)
                        else:
                            result = tool_obj(**args_copy)
                        raw_observation = "" if result is None else str(result)
                except Exception as exc:
                    raised_exc = exc
                    error_text = f"{type(exc).__name__}: {exc}"
                    raw_observation = f"Tool execution error ({tool_name}): {error_text}"
                finally:
                    current_tool_call_context.clear()
                    current_session_context.clear()
                    completed_mono = time.monotonic()
                    completed_wall = time.time()
                    with self._lock:
                        # The command, fetch or search wrapper reports actual cancellation.
                        # A Stop racing publication cannot change an observed outcome.
                        status = classify_async_tool_status(
                            tool_name,
                            raw_observation,
                            raised_exception=raised_exc,
                            aborted=aborted,
                        )
                        job.completed_at = completed_mono
                        job.wall_completed_at = completed_wall
                        job.raw_observation = raw_observation
                        job.error = error_text
                        job.status = status
                        self._running_jobs.pop(job_id, None)
                        self._inbox.end_work()
                        self._inbox.publish("tool_result", job, ordinary=False)

            thread = threading.Thread(
                target=ctx.run,
                args=(_worker,),
                name=f"async-tool-{tool_name}-{job_id}",
                daemon=True,
            )
            self._running_jobs[job_id] = job
            self._threads.append(thread)
            self._inbox.begin_work()
            try:
                thread.start()
            except Exception:
                self._running_jobs.pop(job_id, None)
                self._threads.pop()
                self._inbox.end_work()
                raise

        return job

    def has_running_jobs(self) -> bool:
        with self._lock:
            return bool(self._running_jobs)

    def has_undelivered_completions(self) -> bool:
        return self._inbox.has_pending(kind="tool_result")

    def running_jobs_snapshot(self) -> list[AsyncToolJob]:
        with self._lock:
            return list(self._running_jobs.values())

    def pending_completed_count(self) -> int:
        return self._inbox.pending_count(kind="tool_result")

    def drain_completed(self) -> list[AsyncToolJob]:
        """Drain and return all completed jobs currently queued in FIFO order."""
        return [
            item.payload  # type: ignore[misc]
            for item in self._inbox.take_by_kind("tool_result")
        ]

    def wait_for_next_completion(
        self,
        check_abort: Callable[[], bool] | None = None,
        poll_interval: float = WAIT_POLL_SECONDS,
    ) -> list[AsyncToolJob]:
        """Block until at least one job completes, all finish, or abort triggers."""
        interval = max(0.001, float(poll_interval))
        while True:
            if check_abort is not None and check_abort():
                return []
            with self._condition:
                if self._cancelled:
                    return []
                items = self._inbox.take_by_kind("tool_result")
                if items:
                    return [item.payload for item in items]  # type: ignore[misc]
                if not self._running_jobs:
                    return []
                self._condition.wait(timeout=interval)

    def cancel_and_join(self, join_timeout: float | None = None) -> None:
        """Abort any still-running background jobs, join all worker threads, and clean up."""
        with self._lock:
            self._cancelled = True
            had_running = bool(self._running_jobs)
            scopes_to_abort = set(self._used_abort_scopes) if had_running else set()
            fallback_scope = self._fallback_abort_scope_id
            if fallback_scope is not None:
                scopes_to_abort.add(fallback_scope)
            threads = list(self._threads)
            self._inbox.wake()

        if scopes_to_abort:
            from backend.agent.agent_runner import run_abort_manager

            for scope_id in scopes_to_abort:
                run_abort_manager.abort(scope_id)

        deadline = (
            None
            if join_timeout is None
            else time.monotonic() + max(0.0, float(join_timeout))
        )
        for thread in threads:
            if thread is threading.current_thread():
                continue
            if deadline is None:
                thread.join()
            else:
                remaining = max(0.0, deadline - time.monotonic())
                thread.join(timeout=remaining)

        if fallback_scope is not None:
            from backend.agent.agent_runner import run_abort_manager

            run_abort_manager.cleanup(fallback_scope)
