"""Turn-parallel execution for tool calls emitted by one model response."""

import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

from backend.utils.logger import get_logger


logger = get_logger(__name__)


@dataclass
class ExecutionStage:
    stage_id: int
    parallel: bool
    tool_calls: list
    results: list = field(default_factory=list)


@dataclass
class ExecutionPlan:
    stages: list[ExecutionStage] = field(default_factory=list)

    @property
    def total_tools(self) -> int:
        return sum(len(stage.tool_calls) for stage in self.stages)

    def to_dict(self) -> dict:
        return {
            "stages": [
                {
                    "stage_id": stage.stage_id,
                    "parallel": stage.parallel,
                    "tools": [
                        {
                            "call_id": call.id,
                            "name": call.function.name,
                            "args": call.function.arguments
                            if isinstance(call.function.arguments, dict)
                            else {},
                            "status": "pending",
                        }
                        for call in stage.tool_calls
                    ],
                }
                for stage in self.stages
            ]
        }


@dataclass
class OrchestrationProgress:
    """Track terminal statuses for a single model turn on the agent thread."""

    total_tools: int
    orchestration_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started_at: float = field(default_factory=time.monotonic)
    statuses: dict[str, str] = field(default_factory=dict)
    _done_emitted: bool = field(default=False, repr=False)

    def event(self, event_type: str, **fields) -> dict:
        return {
            "_orchestration_event": True,
            "type": event_type,
            "orchestration_id": self.orchestration_id,
            **fields,
        }

    def done_if_settled(self) -> list[dict]:
        if self._done_emitted:
            return []
        statuses = list(self.statuses.values())
        if len(statuses) != self.total_tools or "running" in statuses:
            return []
        self._done_emitted = True
        return [self.event(
            "orchestration_done",
            total_tools=self.total_tools,
            duration_ms=(time.monotonic() - self.started_at) * 1000,
            **{status: statuses.count(status) for status in
               ("completed", "failed", "timeout", "skipped", "aborted")},
        )]


@dataclass
class ToolResult:
    call_id: str
    tool_name: str
    status: str
    output: Any = None
    error: str = ""
    duration_ms: float = 0
    mcp_result: Any = None


class DependencyAnalyzer:
    """Compatibility facade whose only rule is one model turn, one stage."""

    def analyze(self, tool_calls: list) -> ExecutionPlan:
        if not tool_calls:
            return ExecutionPlan()
        return ExecutionPlan(
            stages=[
                ExecutionStage(
                    stage_id=0,
                    parallel=len(tool_calls) > 1,
                    tool_calls=list(tool_calls),
                )
            ]
        )


def execute_tool_call(
    call,
    tools: dict,
    event_callback: Callable[[dict], None] | None = None,
    turn_dispatch_id: str | None = None,
) -> ToolResult:
    """Execute one admitted call and normalize its result for either execution path."""
    tool_name = call.function.name
    if event_callback:
        event_callback(
            {"type": "orchestration_update", "call_id": call.id, "status": "running"}
        )
    tool = tools.get(tool_name)
    if tool is None:
        result = ToolResult(call.id, tool_name, "failed", error=f"Tool '{tool_name}' not found")
        if event_callback:
            event_callback(
                {
                    "type": "orchestration_update",
                    "call_id": call.id,
                    "status": "failed",
                    "error": result.error,
                }
            )
        return result

    from backend.agent.agent_runner import current_session_context, current_tool_call_context
    from backend.mcp.contracts import MCPToolInvocationResult

    previous_session = current_session_context.get()
    previous_scope = current_session_context.get_abort_scope()
    previous_call = current_tool_call_context.get_call_id()
    previous_dispatch = current_tool_call_context.get_turn_dispatch_id()
    started = time.perf_counter()
    try:
        current_session_context.set(
            getattr(tool, "_injected_session_id", None),
            getattr(tool, "_injected_abort_scope_id", None),
        )
        current_tool_call_context.set(call.id, turn_dispatch_id)
        arguments = call.function.arguments
        if isinstance(arguments, str):
            arguments = json.loads(arguments)
        if not isinstance(arguments, dict):
            raise ValueError("tool arguments must be an object")
        output = tool.forward(**arguments) if callable(getattr(tool, "forward", None)) else tool(**arguments)
        duration_ms = (time.perf_counter() - started) * 1000
        if isinstance(output, MCPToolInvocationResult):
            status = "failed" if output.is_error and output.status == "completed" else output.status
            result = ToolResult(
                call.id, tool_name, status, output=output.observation,
                error=output.error or output.error_code or "", duration_ms=duration_ms,
                mcp_result=output,
            )
        else:
            result = ToolResult(call.id, tool_name, "completed", output=output, duration_ms=duration_ms)
        if event_callback:
            result_text = "" if result.output is None else str(result.output)
            event_callback(
                {
                    "type": "orchestration_update",
                    "call_id": call.id,
                    "status": result.status,
                    "error": result.error,
                    "result_preview": result_text,
                    "duration_ms": duration_ms,
                }
            )
        return result
    except Exception as exc:
        duration_ms = (time.perf_counter() - started) * 1000
        result = ToolResult(call.id, tool_name, "failed", error=str(exc), duration_ms=duration_ms)
        if event_callback:
            event_callback(
                {
                    "type": "orchestration_update",
                    "call_id": call.id,
                    "status": "failed",
                    "error": str(exc),
                    "duration_ms": duration_ms,
                }
            )
        return result
    finally:
        if previous_call is None:
            current_tool_call_context.clear()
        else:
            current_tool_call_context.set(previous_call, previous_dispatch)
        if previous_session is None:
            current_session_context.clear()
        else:
            current_session_context.set(previous_session, previous_scope)


class PlanExecutor:
    def execute(
        self,
        plan: ExecutionPlan,
        tools: dict,
        event_callback: Callable[[dict], None] | None = None,
        *,
        turn_dispatch_id: str | None = None,
    ) -> list[ToolResult]:
        results: list[ToolResult] = []
        for stage in plan.stages:
            if len(stage.tool_calls) == 1:
                stage_results = [
                    execute_tool_call(
                        stage.tool_calls[0], tools, event_callback, turn_dispatch_id
                    )
                ]
            else:
                with ThreadPoolExecutor(max_workers=min(len(stage.tool_calls), 16)) as pool:
                    futures = [
                        pool.submit(
                            execute_tool_call,
                            call,
                            tools,
                            event_callback,
                            turn_dispatch_id,
                        )
                        for call in stage.tool_calls
                    ]
                    stage_results = [future.result() for future in futures]
            stage.results = stage_results
            results.extend(stage_results)
        return results


class ToolOrchestrator:
    def __init__(self):
        self.analyzer = DependencyAnalyzer()
        self.executor = PlanExecutor()

    def analyze(self, tool_calls: list) -> ExecutionPlan:
        return self.analyzer.analyze(tool_calls)

    def execute(
        self,
        plan: ExecutionPlan,
        tools: dict,
        event_callback: Callable[[dict], None] | None = None,
        *,
        turn_dispatch_id: str | None = None,
    ) -> list[ToolResult]:
        return self.executor.execute(
            plan, tools, event_callback, turn_dispatch_id=turn_dispatch_id
        )
