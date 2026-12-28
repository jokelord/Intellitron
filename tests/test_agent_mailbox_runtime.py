"""End-to-end runtime, control-tool, lifecycle cleanup, and race tests for Agent Mailbox (T6–T8, T11)."""
from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from smolagents.memory import ActionStep
from smolagents.models import ChatMessage
from smolagents.monitoring import Timing
from smolagents.tools import Tool

from backend.agent.agent_mailbox import AgentMailbox
from backend.agent.agent_messages import AgentMessageStep
from backend.agent.agent_runner import (
    AgentRunner,
    AgentSession,
    SessionBusyError,
    abort_manager,
    current_session_context,
    session_request_manager,
)
from backend.agent.text_tool_protocol import TextToolProtocolError
from backend.agent.tool_configuration import (
    AgentToolConfigurationError,
    AgentToolConfigurationRequest,
)
from backend.config import get_config
from backend.security.capabilities import build_session_capability
from backend.cycle.executor import CycleExecutor
from backend.cycle.models import CycleStartRequest, CycleStepRequest
from backend.llm_service import GenerationResult
from backend.session_hub_runtime import SessionHubRuntime


def _tc(protocol: str, name: str, args: dict[str, object]) -> str:
    if protocol == "qwen35-native":
        parts = [f"<tool_call>\n<function={name}>"]
        for k, v in args.items():
            if v is None:
                continue
            rendered = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
            parts.append(f"<parameter={k}>\n{rendered}\n</parameter>")
        parts.append("</function>\n</tool_call>")
        return "\n".join(parts)
    payload = json.dumps({"name": name, "arguments": args}, indent=2, ensure_ascii=False)
    return f"<<TOOL_CALL>>\n{payload}\n<<END_TOOL_CALL>>"


def _multi_tc(protocol: str, calls: list[tuple[str, dict[str, object]]]) -> str:
    return "\n\n".join(_tc(protocol, name, args) for name, args in calls)


def _flatten_messages(messages) -> str:
    parts: list[str] = []
    for msg in messages or ():
        content = getattr(msg, "content", msg)
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    parts.append(str(item.get("text", "")))
        else:
            parts.append(str(content or ""))
    return "\n".join(parts)


def _make_config(
    tmp_path,
    *,
    protocol: str = "qwen35-native",
    limit: int = 3,
    async_enabled: bool = True,
    max_steps: int = 12,
    backend_provider: str = "sglang",
    child_timeout: float = 30.0,
):
    cfg = deepcopy(get_config())
    cfg.model.model_type = "text"
    cfg.inference.tool_protocol = protocol
    cfg.inference.active_backend = backend_provider
    cfg.agent.entry_agent_name = "manager_agent"
    cfg.agent.enabled_agent_profiles = [
        "coordinator_1",
        "coordinator_2",
        "manager_agent",
        "basic_agent",
    ]
    cfg.agent.manager_agent_max_parallel_children = limit
    cfg.agent.manager_agent_child_timeout_seconds = child_timeout
    cfg.agent.max_steps = max_steps
    cfg.agent.session_temp_base_dir = str(tmp_path / "sessions")
    cfg.agent.async_tool_execution.enabled = async_enabled
    cfg.agent.async_tool_execution.timeout_threshold_seconds = 60.0
    cfg.compact.enabled = False
    return cfg


def _assert_no_leaks(runner: AgentRunner) -> None:
    with runner._child_agent_lock:
        alive_workers = [
            (run_id, asgn_id)
            for run_id, bucket in runner._mailbox_workers.items()
            for asgn_id, worker in bucket.items()
            if worker.thread is not None and worker.thread.is_alive()
        ]
    assert alive_workers == [], f"leaked child supervisor workers: {alive_workers}"
    for sid in runner.sessions.session_ids():
        sess = runner.sessions.get(sid)
        if sess is not None:
            assert sess.capture_active_run_scopes() == frozenset(), (
                f"leaked run scopes on {sid}"
            )


class _SyncTool(Tool):
    name = "read_file"
    description = "Deterministic synchronous tool."
    inputs = {"file_path": {"type": "string", "description": "File path."}}
    output_type = "string"

    def __init__(self, on_call=None):
        super().__init__()
        self.calls: list[str] = []
        self.on_call = on_call

    def forward(self, file_path: str) -> str:
        self.calls.append(file_path)
        if callable(self.on_call):
            self.on_call(file_path)
        return f"sync-content:{file_path}"


class _GatedAsyncTool(Tool):
    name = "exec_command"
    description = "Deterministic gated async tool."
    inputs = {
        "command": {"type": "string", "description": "Command."},
        "timeout": {"type": "number", "nullable": True, "description": "Timeout.", "default": 60},
    }
    output_type = "string"

    def __init__(self, started: threading.Event, gate: threading.Event):
        super().__init__()
        self.started = started
        self.gate = gate
        self.calls: list[tuple[str, float | None]] = []

    def forward(self, command: str, timeout: float | None = 60) -> str:
        self.calls.append((command, timeout))
        self.started.set()
        self.gate.wait(timeout=5.0)
        return f"async-output:{command}"


# ---------------------------------------------------------------------------
# Task 6 — Non-blocking dispatch, pause/wake, frozen capacity, single-stage mix
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manager_can_work_and_redispatch_while_b_is_gated(tmp_path):
    """Plan T6 + Audit Ruling 1: manager reads A and dispatches C while B is still gated."""
    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=3)
    sid = str(uuid4())
    release_b = threading.Event()
    b_entered = threading.Event()
    c_started = threading.Event()
    manager_read_done = threading.Event()
    next_manager_input = {"text": ""}
    manager_calls = {"n": 0}
    first_receipt_texts: list[str] = []

    service = MagicMock(config=cfg, active_backend="sglang")
    service.get_stream_usage.return_value = {}

    def fake_chat(**kwargs):
        cur_sid = current_session_context.get() or ""
        flat = _flatten_messages(kwargs.get("messages"))
        if cur_sid == sid:
            manager_calls["n"] += 1
            if manager_calls["n"] == 1:
                text = _multi_tc("qwen35-native", [
                    ("dispatching_parallel_agent", {
                        "child_id": "reader-a",
                        "task": "Inspect independent source A fast and report.",
                    }),
                    ("dispatching_parallel_agent", {
                        "child_id": "reader-b",
                        "task": "Inspect independent source B slowly and report.",
                    }),
                ])
            elif "A-report" in flat and not c_started.is_set():
                next_manager_input["text"] = flat
                manager_read_done.set()
                text = _tc("qwen35-native", "dispatching_parallel_agent", {
                    "child_id": "reader-c",
                    "task": "Inspect follow-up source C while B still runs.",
                })
            elif "C-report" in flat and not release_b.is_set():
                release_b.set()
                text = "Waiting for reader-b."
            elif "B-report" in flat:
                text = _tc("qwen35-native", "final_answer", {"answer": "All three synthesized."})
            else:
                text = "Waiting for A."
        elif "reader-a" in cur_sid:
            # Instantaneous completion tests Audit Ruling 1 (frozen decision-time capacity snapshot).
            text = _tc("qwen35-native", "final_answer", {"answer": "A-report"})
        elif "reader-b" in cur_sid:
            b_entered.set()
            release_b.wait(timeout=5.0)
            text = _tc("qwen35-native", "final_answer", {"answer": "B-report"})
        else:
            c_started.set()
            text = _tc("qwen35-native", "final_answer", {"answer": "C-report"})
        return iter([{"content": text}]) if kwargs.get("stream") else GenerationResult(text=text)

    service.chat.side_effect = fake_chat
    runner = AgentRunner(service, cfg, session_hub_runtime=SessionHubRuntime())
    try:
        stage = runner.stage_agent_request_admission(sid, "tool_calling", None, 0)
        events: list[dict] = []
        async for chunk in runner.run_stream(
            sid,
            "Dispatch A and B, work on A, dispatch C while B runs.",
            mode="tool_calling",
            admission_stage=stage,
            on_run_registered=lambda *_: None,
        ):
            if chunk.startswith("data: "):
                events.append(json.loads(chunk[6:]))

        assert manager_read_done.is_set()
        assert c_started.is_set()
        assert "A-report" in next_manager_input["text"]
        assert "B-report" not in next_manager_input["text"]

        session = runner.sessions.get(sid)
        assert session is not None
        first_action = next(s for s in session.agent.memory.steps if isinstance(s, ActionStep))
        first_receipts = first_action.canonical_tool_results
        assert [r.status for r in first_receipts] == ["running", "running"]
        first_receipt_texts.extend(r.content for r in first_receipts)
        # Audit Ruling 1: frozen decision-time capacity shows active=2/3 even though A completed immediately!
        assert "active=2/3" in first_receipt_texts[-1]
        assert "available=1" in first_receipt_texts[-1]

        plans = [e for e in events if e.get("type") == "orchestration_plan"]
        assert len(plans) >= 1
        assert len(plans[0]["stages"]) == 1
        original_orchestration_id = plans[0]["orchestration_id"]
        done_ids = [
            e["orchestration_id"]
            for e in events
            if e.get("type") == "orchestration_done"
        ]
        assert done_ids.count(original_orchestration_id) == 1
        assert any(e.get("type") == "content" and e.get("content") == "All three synthesized." for e in events)
        _assert_no_leaks(runner)
    finally:
        release_b.set()
        await runner.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("async_enabled", [True, False])
async def test_one_stage_with_sync_async_and_dispatch(tmp_path, async_enabled):
    """Plan T6: one stage mixes sync tool, async tool (when enabled), and dispatch; mailbox works with async_enabled=False."""
    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=2, async_enabled=async_enabled)
    sid = str(uuid4())
    tool_started = threading.Event()
    tool_gate = threading.Event()
    child_entered = threading.Event()
    child_gate = threading.Event()
    sync_seen_while_bg_active = {"child_active": False}
    manager_step = {"n": 0}

    service = MagicMock(config=cfg, active_backend="sglang")
    service.get_stream_usage.return_value = {}

    def fake_chat(**kwargs):
        cur_sid = current_session_context.get() or ""
        flat = _flatten_messages(kwargs.get("messages"))
        if cur_sid == sid:
            manager_step["n"] += 1
            if manager_step["n"] == 1:
                calls = [
                    ("dispatching_parallel_agent", {
                        "child_id": "mix-child",
                        "task": "Inspect mixed stage source and report.",
                    }),
                    ("read_file", {"file_path": "/tmp/mix.txt"}),
                ]
                if async_enabled:
                    calls.append(("exec_command", {"command": "long-job", "timeout": 120}))
                text = _multi_tc("qwen35-native", calls)
            elif "mix-child-done" in flat and (not async_enabled or "async-output:long-job" in flat):
                text = _tc("qwen35-native", "final_answer", {"answer": "mixed-stage-complete"})
            else:
                # Release both background sources while manager pauses to wait.
                child_gate.set()
                tool_gate.set()
                text = "Waiting for mixed background work."
        else:
            child_entered.set()
            child_gate.wait(timeout=5.0)
            text = _tc("qwen35-native", "final_answer", {"answer": "mix-child-done"})
        return iter([{"content": text}]) if kwargs.get("stream") else GenerationResult(text=text)

    service.chat.side_effect = fake_chat
    runner = AgentRunner(service, cfg, session_hub_runtime=SessionHubRuntime())

    sync_tool = _SyncTool(
        on_call=lambda _path: sync_seen_while_bg_active.__setitem__(
            "child_active", child_entered.wait(timeout=2.0)
        )
    )
    async_tool = _GatedAsyncTool(tool_started, tool_gate)
    real_build = runner._build_profile_agent

    def patched_build(profile_name, *args, **kwargs):
        agent = real_build(profile_name, *args, **kwargs)
        if profile_name == "manager_agent":
            agent.tools["read_file"] = sync_tool
            agent.tools["exec_command"] = async_tool
        return agent

    try:
        with patch.object(runner, "_build_profile_agent", side_effect=patched_build):
            stage = runner.stage_agent_request_admission(sid, "tool_calling", None, 0)
            result = await runner.run_sync(
                sid,
                "Run mixed stage.",
                mode="tool_calling",
                admission_stage=stage,
                on_run_registered=lambda *_: None,
            )
        assert result["answer"] == "mixed-stage-complete"
        assert sync_tool.calls == ["/tmp/mix.txt"]
        # Background dispatch was started before synchronous sibling finished.
        assert sync_seen_while_bg_active["child_active"] is True
        if async_enabled:
            assert tool_started.is_set()
        _assert_no_leaks(runner)
    finally:
        child_gate.set()
        tool_gate.set()
        await runner.shutdown()


# ---------------------------------------------------------------------------
# Task 7 — Role-specific send tools, visibility, non-blocking Q&A, parser guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("protocol", ["legacy_text", "qwen35-native"])
@pytest.mark.parametrize("async_enabled", [False, True])
def test_control_tool_visibility_by_context(tmp_path, protocol, async_enabled):
    """Plan T7: exact visibility of send_child_message / send_manager_message across all contexts."""
    cfg = _make_config(tmp_path, protocol=protocol, async_enabled=async_enabled)
    runner = AgentRunner(MagicMock(config=cfg, active_backend="sglang"), cfg)
    empty_snapshot = runner.tool_catalog.resolve_candidate(
        AgentToolConfigurationRequest(
            schema_version=1,
            catalog_revision=runner.tool_catalog.catalog_revision,
            manager_agent_tools=[],
            basic_agent_tools=[],
        )
    )
    sends = {"send_child_message", "send_manager_message"}

    def _tool_names(profile: str, *, is_child: bool = False) -> tuple[set[str], str]:
        sess = AgentSession(
            session_id=f"vis-{profile}-{is_child}",
            agent=MagicMock(),
            mode="tool_calling",
            tool_protocol=protocol,
            current_agent_name=profile,
            tool_configuration_snapshot=empty_snapshot,
            is_child_context=is_child,
        )
        agent = runner._build_profile_agent(profile, session=sess, tool_snapshot=empty_snapshot)
        names = {t.name for t in agent.tools_and_managed_agents if hasattr(t, "name")}
        prompt = agent.initialize_system_prompt()
        return names, prompt

    manager_names, manager_prompt = _tool_names("manager_agent", is_child=False)
    child_names, child_prompt = _tool_names("basic_agent", is_child=True)
    standalone_names, standalone_prompt = _tool_names("basic_agent", is_child=False)
    coord1_names, _ = _tool_names("coordinator_1", is_child=False)
    coord2_names, _ = _tool_names("coordinator_2", is_child=False)
    coordinator_names = coord1_names | coord2_names

    assert manager_names & sends == {"send_child_message"}
    assert child_names & sends == {"send_manager_message"}
    assert not (standalone_names | coordinator_names) & sends

    assert "send_child_message" in manager_prompt
    assert "send_manager_message" not in manager_prompt
    assert "send_manager_message" in child_prompt
    assert "send_child_message" not in child_prompt
    assert "send_manager_message" not in standalone_prompt
    assert "send_child_message" not in standalone_prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["legacy_text", "qwen35-native"])
async def test_nonblocking_question_and_reply(tmp_path, protocol):
    """Plan T7: child question does not block child; manager sends instruction + reply to B only, not A."""
    cfg = _make_config(tmp_path, protocol=protocol, limit=3)
    sid = str(uuid4())
    child_next_request = threading.Event()
    reply_released = threading.Event()
    received_by_a: list[str] = []
    received_by_b: list[str] = []
    manager_step = {"n": 0}
    b_step = {"n": 0}
    state: dict[str, str] = {}

    service = MagicMock(config=cfg, active_backend="sglang")
    service.get_stream_usage.return_value = {}

    def fake_chat(**kwargs):
        cur_sid = current_session_context.get() or ""
        flat = _flatten_messages(kwargs.get("messages"))
        if cur_sid == sid:
            manager_step["n"] += 1
            if manager_step["n"] == 1:
                text = _multi_tc(protocol, [
                    ("dispatching_parallel_agent", {
                        "child_id": "reader-a",
                        "task": "Inspect source A independently and report.",
                    }),
                    ("dispatching_parallel_agent", {
                        "child_id": "reader-b",
                        "task": "Inspect source B, ask a question, read manager replies, then report.",
                    }),
                ])
            elif "need-scope-check" in flat and "replied" not in state:
                assert child_next_request.wait(timeout=5.0)
                m_asgn = re.search(r"child=reader-b assignment=([^\s]+)", flat)
                m_qid = re.search(r'<agent_mailbox_message id="([^"]+)"[^>]*from="reader-b"[^>]*kind="question"', flat)
                assert m_asgn and m_qid, flat
                state["replied"] = "yes"
                text = _multi_tc(protocol, [
                    ("send_child_message", {
                        "assignment_id": m_asgn.group(1),
                        "message": "instruction-b",
                    }),
                    ("send_child_message", {
                        "assignment_id": m_asgn.group(1),
                        "message": "reply-b",
                        "reply_to": m_qid.group(1),
                    }),
                ])
                reply_released.set()
            elif "a-done" in flat and "b-done" in flat:
                text = _tc(protocol, "final_answer", {"answer": "qa-roundtrip-ok"})
            else:
                text = "Waiting."
        elif "reader-a" in cur_sid:
            # Wait until reply_released so we prove A never receives B's messages.
            reply_released.wait(timeout=5.0)
            for tag in ("instruction-b", "reply-b"):
                if tag in flat:
                    received_by_a.append(tag)
            text = _tc(protocol, "final_answer", {"answer": "a-done"})
        else:
            b_step["n"] += 1
            if b_step["n"] == 1:
                text = _tc(protocol, "send_manager_message", {
                    "kind": "question",
                    "message": "need-scope-check",
                })
            elif b_step["n"] == 2:
                # Immediately enters step 2 BEFORE reply_released is set!
                assert not reply_released.is_set()
                child_next_request.set()
                reply_released.wait(timeout=5.0)
                text = "Waiting for reply."
            else:
                for tag in ("instruction-b", "reply-b"):
                    if tag in flat and tag not in received_by_b:
                        received_by_b.append(tag)
                if len(received_by_b) == 2:
                    text = _tc(protocol, "final_answer", {"answer": "b-done"})
                else:
                    text = "Still waiting for both messages."
        return iter([{"content": text}]) if kwargs.get("stream") else GenerationResult(text=text)

    service.chat.side_effect = fake_chat
    runner = AgentRunner(service, cfg, session_hub_runtime=SessionHubRuntime())
    try:
        stage = runner.stage_agent_request_admission(sid, "tool_calling", None, 0)
        result = await runner.run_sync(
            sid,
            "Run non-blocking Q&A.",
            mode="tool_calling",
            admission_stage=stage,
            on_run_registered=lambda *_: None,
        )
        assert result["answer"] == "qa-roundtrip-ok"
        assert child_next_request.is_set()
        assert received_by_b == ["instruction-b", "reply-b"]
        assert received_by_a == []
        _assert_no_leaks(runner)
    finally:
        reply_released.set()
        await runner.shutdown()


@pytest.mark.asyncio
async def test_late_reply_and_wrong_owner(tmp_path):
    """Plan T7: late reply after child closes returns assignment_closed; wrong owner rejected; premature final_answer blocked."""
    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=2)
    sid = str(uuid4())
    release_child = threading.Event()
    child_entered = threading.Event()
    manager_step = {"n": 0}
    observed: dict[str, object] = {}

    service = MagicMock(config=cfg, active_backend="sglang")
    service.get_stream_usage.return_value = {}

    def fake_chat(**kwargs):
        cur_sid = current_session_context.get() or ""
        flat = _flatten_messages(kwargs.get("messages"))
        if cur_sid == sid:
            manager_step["n"] += 1
            if manager_step["n"] == 1:
                text = _tc("qwen35-native", "dispatching_parallel_agent", {
                    "child_id": "quick-child",
                    "task": "Finish quickly and report.",
                })
            elif manager_step["n"] == 2:
                # Try premature final_answer while quick-child is still gated!
                assert child_entered.wait(timeout=5.0)
                text = _tc("qwen35-native", "final_answer", {"answer": "PREMATURE_MUST_NOT_DELIVER"})
            elif "[final_answer blocked]" in flat and "quick-done" not in flat:
                observed["blocked_feedback"] = True
                release_child.set()
                text = "Waiting for quick-child."
            elif "quick-done" in flat and "late_sent" not in observed:
                m_asgn = re.search(r"child=quick-child assignment=([^\s]+)", flat)
                assert m_asgn, flat
                observed["late_sent"] = m_asgn.group(1)
                text = _multi_tc("qwen35-native", [
                    ("send_child_message", {
                        "assignment_id": m_asgn.group(1),
                        "message": "too-late-reply",
                    }),
                    ("send_child_message", {
                        "assignment_id": "foreign-unknown-asgn",
                        "message": "wrong-target",
                    }),
                ])
            elif "assignment_closed" in flat:
                observed["saw_assignment_closed"] = True
                observed["saw_invalid_target"] = "invalid_target" in flat
                text = _tc("qwen35-native", "final_answer", {"answer": "verified-late-and-blocked"})
            else:
                text = "Waiting."
        else:
            child_entered.set()
            release_child.wait(timeout=5.0)
            text = _tc("qwen35-native", "final_answer", {"answer": "quick-done"})
        return iter([{"content": text}]) if kwargs.get("stream") else GenerationResult(text=text)

    service.chat.side_effect = fake_chat
    runner = AgentRunner(service, cfg, session_hub_runtime=SessionHubRuntime())
    try:
        stage = runner.stage_agent_request_admission(sid, "tool_calling", None, 0)
        result = await runner.run_sync(
            sid,
            "Test premature final_answer and late reply.",
            mode="tool_calling",
            admission_stage=stage,
            on_run_registered=lambda *_: None,
        )
        assert result["answer"] == "verified-late-and-blocked"
        assert observed.get("blocked_feedback") is True
        assert observed.get("saw_assignment_closed") is True
        assert observed.get("saw_invalid_target") is True

        # Verify rejected send receipts mapped to failed canonical tool status!
        session = runner.sessions.get(sid)
        assert session is not None
        send_results = [
            r
            for step in session.agent.memory.steps
            if isinstance(step, ActionStep)
            for r in (getattr(step, "canonical_tool_results", None) or ())
            if r.name == "send_child_message"
        ]
        assert len(send_results) == 2
        assert all(r.status == "failed" for r in send_results)
        assert "assignment_closed" in send_results[0].content
        assert "invalid_target" in send_results[1].content
        _assert_no_leaks(runner)
    finally:
        release_child.set()
        await runner.shutdown()


@pytest.mark.parametrize("protocol", ["legacy_text", "qwen35-native"])
def test_message_parser_rejects_invalid_sibling_before_side_effects(tmp_path, protocol):
    """Plan T7: invalid send_manager_message / send_child_message sibling rejects entire batch before side effects."""
    cfg = _make_config(tmp_path, protocol=protocol, limit=2)
    runner = AgentRunner(MagicMock(config=cfg, active_backend="sglang"), cfg)

    # 1. Manager turn: valid dispatch + invalid send_child_message (extra argument) -> zero launches, zero sends.
    mgr_sess = AgentSession(
        session_id="parse-mgr",
        agent=MagicMock(),
        mode="tool_calling",
        tool_protocol=protocol,
        current_agent_name="manager_agent",
        tool_configuration_snapshot=runner.default_tool_configuration_snapshot,
    )
    mgr_agent = runner._build_profile_agent("manager_agent", session=mgr_sess)
    bad_mgr_batch = _multi_tc(protocol, [
        ("dispatching_parallel_agent", {
            "child_id": "never-started",
            "task": "Must never launch when sibling call is invalid.",
        }),
        ("send_child_message", {
            "assignment_id": "asgn-1",
            "message": "hello",
            "unexpected_field": "boom",
        }),
    ])
    with pytest.raises(TextToolProtocolError):
        mgr_agent.model._resolve_assistant_control(
            bad_mgr_batch, None, mgr_agent.tools_and_managed_agents
        )
    assert runner.child_agent_runs == {}

    # 2. Child turn: valid send_manager_message + invalid enum kind="result" -> rejected before execution.
    child_sess = AgentSession(
        session_id="parse-child",
        agent=MagicMock(),
        mode="tool_calling",
        tool_protocol=protocol,
        current_agent_name="basic_agent",
        tool_configuration_snapshot=runner.default_tool_configuration_snapshot,
        is_child_context=True,
    )
    child_agent = runner._build_profile_agent("basic_agent", session=child_sess)
    bad_child_batch = _multi_tc(protocol, [
        ("send_manager_message", {"kind": "progress", "message": "valid progress"}),
        ("send_manager_message", {"kind": "result", "message": "forged result kind"}),
    ])
    with pytest.raises(TextToolProtocolError):
        child_agent.model._resolve_assistant_control(
            bad_child_batch, None, child_agent.tools_and_managed_agents
        )


# ---------------------------------------------------------------------------
# Task 8 — Finish, cancel, owner reset, quarantine, Stop, max_steps, reuse
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_child_abort_during_manager_wait(tmp_path):
    """Plan T8: aborting child A during manager wait targets only A, keeps sibling B running, delivers A abort once."""
    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=3)
    sid = str(uuid4())
    a_entered = threading.Event()
    b_entered = threading.Event()
    release_b = threading.Event()
    manager_waiting = threading.Event()
    manager_step = {"n": 0}
    aborted_ids: set[str] = set()

    service = MagicMock(config=cfg, active_backend="sglang")
    service.get_stream_usage.return_value = {}

    def fake_chat(**kwargs):
        cur_sid = current_session_context.get() or ""
        flat = _flatten_messages(kwargs.get("messages"))
        if cur_sid == sid:
            manager_step["n"] += 1
            if manager_step["n"] == 1:
                text = _multi_tc("qwen35-native", [
                    ("dispatching_parallel_agent", {
                        "child_id": "abort-a",
                        "task": "Inspect A carefully until aborted.",
                    }),
                    ("dispatching_parallel_agent", {
                        "child_id": "keep-b",
                        "task": "Inspect B carefully and survive sibling abort.",
                    }),
                ])
            elif 'from="abort-a"' in flat and 'status="aborted"' in flat and not release_b.is_set():
                release_b.set()
                text = "A aborted; waiting for B."
            elif "b-survived-report" in flat:
                text = _tc("qwen35-native", "final_answer", {"answer": "handled-abort-and-b"})
            else:
                manager_waiting.set()
                text = "Waiting for children."
        return iter([{"content": text}]) if kwargs.get("stream") else GenerationResult(text=text)

    service.chat.side_effect = fake_chat
    runner = AgentRunner(service, cfg, session_hub_runtime=SessionHubRuntime())

    async def scripted_child(child_run, child_session):
        scope_id = child_session.begin_run()
        req_id = f"req-{child_run.child_name}"
        session_request_manager.set(child_session.session_id, req_id)
        try:
            if child_run.child_name == "abort-a":
                a_entered.set()
                while not child_session.check_aborted():
                    await asyncio.sleep(0.01)
                return ""
            b_entered.set()
            await asyncio.to_thread(release_b.wait, 5.0)
            return "b-survived-report"
        finally:
            session_request_manager.clear(child_session.session_id, req_id)
            child_session.finish_run(scope_id)

    runner._run_child_agent_to_final_report = scripted_child

    def fake_targeted_abort(req_id, _url, *, fallback_to_abort_all=False):
        assert fallback_to_abort_all is False
        aborted_ids.add(req_id)

    try:
        with patch("backend.llm_service.abort_request_by_id", side_effect=fake_targeted_abort):
            stage = runner.stage_agent_request_admission(sid, "tool_calling", None, 0)
            run_task = asyncio.create_task(
                runner.run_sync(
                    sid,
                    "Dispatch A and B, abort A.",
                    mode="tool_calling",
                    admission_stage=stage,
                    on_run_registered=lambda *_: None,
                )
            )
            assert await asyncio.to_thread(a_entered.wait, 5.0)
            assert await asyncio.to_thread(b_entered.wait, 5.0)
            assert await asyncio.to_thread(manager_waiting.wait, 5.0)

            child_a_id = runner.child_agent_sessions_by_key[(sid, "abort-a")]
            child_b_id = runner.child_agent_sessions_by_key[(sid, "keep-b")]
            child_b_session = runner.sessions.get(child_b_id)
            abort_resp = await asyncio.wait_for(runner.abort_child_agent_run(child_a_id), timeout=5.0)
            assert abort_resp["status"] == "aborted"
            assert aborted_ids == {"req-abort-a"}
            assert child_b_session is not None and child_b_session.check_aborted() is False

            result = await asyncio.wait_for(run_task, timeout=5.0)
            assert result["answer"] == "handled-abort-and-b"

        session = runner.sessions.get(sid)
        assert session is not None
        report_asgns = [
            s.envelope.assignment_id
            for s in session.agent.memory.steps
            if isinstance(s, AgentMessageStep) and s.envelope.sender == "abort-a" and s.envelope.kind == "result"
        ]
        assert len(report_asgns) == 1
        _assert_no_leaks(runner)
    finally:
        release_b.set()
        await runner.shutdown()


@pytest.mark.asyncio
async def test_stop_between_reserve_and_registration(tmp_path):
    """Plan T8: Stop arriving between mailbox.reserve and start_gate release cleans up reserved slots cleanly."""
    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=2)
    runner = AgentRunner(MagicMock(config=cfg, active_backend="sglang"), cfg, session_hub_runtime=SessionHubRuntime())
    sid = str(uuid4())
    session = AgentSession(
        session_id=sid,
        agent=MagicMock(),
        mode="tool_calling",
        capability=build_session_capability(cfg, session_id=sid, mode="tool_calling"),
        tool_protocol="qwen35-native",
        current_agent_name="manager_agent",
        tool_configuration_snapshot=runner.default_tool_configuration_snapshot,
    )
    runner.sessions.put(session)
    mailbox = AgentMailbox(owner=session, run_id="stop-window", limit=2, config=cfg.agent.mailbox)
    session._active_mailbox = mailbox

    child_started = threading.Event()

    async def should_not_run(child_run, child_session):
        child_started.set()
        return "unexpected"

    runner._run_child_agent_to_final_report = should_not_run
    try:
        reservations = mailbox.reserve("d-stop", [("c1", "unregistered-a"), ("c2", "registered-b")])
        assert [r.status for r in reservations] == ["reserved", "reserved"]
        assert mailbox.snapshot().active == 2

        # Launch ONLY registered-b (still held behind start_gate); leave unregistered-a purely reserved!
        worker_b = runner._launch_child(
            session, reservations[1], "Task for B before stop.", mailbox, orchestration_id="o-stop"
        )
        # Stop arrives BEFORE start_gate is released and BEFORE unregistered-a is launched.
        assert runner.abort_session(sid) is True
        assert mailbox.closed_for_stop is True

        runner._close_mailbox_run(mailbox, workers={reservations[1].assignment_id: worker_b}, cancel=True)
        assert not child_started.is_set()
        assert mailbox.snapshot().active == 0
        assert mailbox.snapshot().available == 2
        _assert_no_leaks(runner)
    finally:
        await runner.shutdown()


@pytest.mark.asyncio
async def test_explicit_reset_has_no_circular_wait(tmp_path):
    """Plan T8: slot stays held while reset is blocked, then releases cleanly and reuses shell with fresh agent."""
    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=2)
    runner = AgentRunner(MagicMock(config=cfg, active_backend="sglang"), cfg, session_hub_runtime=SessionHubRuntime())
    sid = str(uuid4())
    session = AgentSession(
        session_id=sid,
        agent=MagicMock(),
        mode="tool_calling",
        capability=build_session_capability(cfg, session_id=sid, mode="tool_calling"),
        tool_protocol="qwen35-native",
        current_agent_name="manager_agent",
        tool_configuration_snapshot=runner.default_tool_configuration_snapshot,
    )
    runner.sessions.put(session)
    mailbox = AgentMailbox(owner=session, run_id="reset-gate-run", limit=2, config=cfg.agent.mailbox)
    session._active_mailbox = mailbox

    child_entered = threading.Event()
    reset_entered = threading.Event()
    release_reset = threading.Event()

    async def gated_child(child_run, child_session):
        scope_id = child_session.begin_run()
        try:
            child_entered.set()
            while not child_session.check_aborted():
                await asyncio.sleep(0.01)
            return ""
        finally:
            child_session.finish_run(scope_id)

    runner._run_child_agent_to_final_report = gated_child
    real_reset = runner._reset_child_model_context

    def blocked_reset(child_session, child_run=None):
        reset_entered.set()
        release_reset.wait(timeout=5.0)
        return real_reset(child_session, child_run)

    try:
        res = mailbox.reserve("d-1", [("c-1", "reset-child")])[0]
        old_assignment_id = res.assignment_id
        assert old_assignment_id is not None
        worker = runner._launch_child(
            session, res, "Inspect source before explicit abort.", mailbox, orchestration_id="o-1"
        )
        worker.release_start_gate()
        assert await asyncio.to_thread(child_entered.wait, 5.0)

        old_child_session = worker.child_session
        old_agent = old_child_session.agent
        available_before_abort = mailbox.snapshot().available
        assert available_before_abort == 1

        with patch.object(runner, "_reset_child_model_context", side_effect=blocked_reset):
            abort_task = asyncio.create_task(runner.abort_child_agent_run(old_child_session.session_id))
            assert await asyncio.to_thread(reset_entered.wait, 5.0)
            available_while_reset_blocked = mailbox.snapshot().available
            assert available_while_reset_blocked == available_before_abort

            release_reset.set()
            abort_resp = await asyncio.wait_for(abort_task, timeout=5.0)

        assert abort_resp["status"] == "aborted"
        assert await asyncio.to_thread(worker.done_event.wait, 5.0)
        assert mailbox.snapshot().available == 2

        # Re-dispatch same child_id -> reuses shell with brand-new agent.
        res2 = mailbox.reserve("d-2", [("c-2", "reset-child")])[0]
        assert res2.status == "reserved" and res2.assignment_id is not None
        runner._run_child_agent_to_final_report = MagicMock(side_effect=lambda cr, cs: asyncio.sleep(0, result="fresh"))
        worker2 = runner._launch_child(
            session, res2, "Inspect fresh context after reset.", mailbox, orchestration_id="o-2"
        )
        worker2.release_start_gate()
        assert await asyncio.to_thread(worker2.done_event.wait, 5.0)
        new_child_session = worker2.child_session
        assert new_child_session is old_child_session
        assert new_child_session.agent is not old_agent

        ready = mailbox.manager.inbox.take_ready()
        report_ids = [item.payload.assignment_id for item in ready if item.payload.kind == "result"]
        assert report_ids.count(old_assignment_id) == 1
        _assert_no_leaks(runner)
    finally:
        release_reset.set()
        runner._close_mailbox_run(mailbox, cancel=True)
        await runner.shutdown()


@pytest.mark.asyncio
async def test_cancelled_abort_request_still_resets_and_releases(tmp_path):
    """Plan T8: cancelling abort_child_agent_run after quiescence and before reset still finishes reset & releases slot."""
    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=2)
    runner = AgentRunner(MagicMock(config=cfg, active_backend="sglang"), cfg, session_hub_runtime=SessionHubRuntime())
    sid = str(uuid4())
    session = AgentSession(
        session_id=sid,
        agent=MagicMock(),
        mode="tool_calling",
        capability=build_session_capability(cfg, session_id=sid, mode="tool_calling"),
        tool_protocol="qwen35-native",
        current_agent_name="manager_agent",
        tool_configuration_snapshot=runner.default_tool_configuration_snapshot,
    )
    runner.sessions.put(session)
    mailbox = AgentMailbox(owner=session, run_id="cancel-abort-run", limit=2, config=cfg.agent.mailbox)
    session._active_mailbox = mailbox

    child_entered = threading.Event()
    reset_entered = threading.Event()
    release_reset = threading.Event()
    reset_count = {"n": 0}

    async def gated_child(child_run, child_session):
        scope_id = child_session.begin_run()
        try:
            child_entered.set()
            while not child_session.check_aborted():
                await asyncio.sleep(0.01)
            return ""
        finally:
            child_session.finish_run(scope_id)

    runner._run_child_agent_to_final_report = gated_child
    real_reset = runner._reset_child_model_context

    def counted_reset(child_session, child_run=None):
        reset_entered.set()
        release_reset.wait(timeout=5.0)
        reset_count["n"] += 1
        return real_reset(child_session, child_run)

    try:
        res = mailbox.reserve("d-1", [("c-1", "cancel-target")])[0]
        worker = runner._launch_child(
            session, res, "Inspect source until cancelled abort request.", mailbox, orchestration_id="o-1"
        )
        worker.release_start_gate()
        assert await asyncio.to_thread(child_entered.wait, 5.0)
        available_before = mailbox.snapshot().available

        with patch.object(runner, "_reset_child_model_context", side_effect=counted_reset):
            abort_task = asyncio.create_task(
                runner.abort_child_agent_run(worker.child_session.session_id)
            )
            assert await asyncio.to_thread(reset_entered.wait, 5.0)
            abort_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await abort_task

            release_reset.set()
            assert await asyncio.to_thread(worker.done_event.wait, 5.0)

        released_slots = mailbox.snapshot().available - available_before
        assert (reset_count["n"], released_slots) == (1, 1)
        assert worker.child_run.lifecycle_state == "closed"
        _assert_no_leaks(runner)
    finally:
        release_reset.set()
        runner._close_mailbox_run(mailbox, cancel=True)
        await runner.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "injected_error",
    [
        SessionBusyError("reset-busy"),
        AgentToolConfigurationError("tool_prompt_render_failed", "render boom"),
    ],
)
async def test_reset_failure_quarantines_and_releases(tmp_path, injected_error):
    """Plan T8: reset failure records error, quarantines context (redispatch -> child_busy), releases slot, allows retry."""
    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=2)
    runner = AgentRunner(MagicMock(config=cfg, active_backend="sglang"), cfg, session_hub_runtime=SessionHubRuntime())
    sid = str(uuid4())
    session = AgentSession(
        session_id=sid,
        agent=None,
        mode="tool_calling",
        capability=build_session_capability(cfg, session_id=sid, mode="tool_calling"),
        tool_protocol="qwen35-native",
        current_agent_name="manager_agent",
        tool_configuration_snapshot=runner.default_tool_configuration_snapshot,
    )
    runner.sessions.put(session)
    agent = runner._build_profile_agent("manager_agent", session=session)
    session.agent = session.active_agent = agent
    mailbox = AgentMailbox(owner=session, run_id="quarantine-run", limit=2, config=cfg.agent.mailbox)
    agent._active_mailbox = mailbox
    agent._active_mailbox_endpoint = mailbox.manager
    agent._assignments_pending_receipt = set()
    agent._assignment_receipt_recorded = set()
    agent._assignment_progress = {}
    agent._dispatch_groups = {}
    agent._active_child_workers = {}
    session._active_mailbox = mailbox

    child_entered = threading.Event()

    async def gated_child(child_run, child_session):
        scope_id = child_session.begin_run()
        try:
            child_entered.set()
            while not child_session.check_aborted():
                await asyncio.sleep(0.01)
            return ""
        finally:
            child_session.finish_run(scope_id)

    runner._run_child_agent_to_final_report = gated_child
    real_reset = runner._reset_child_model_context
    should_fail = {"flag": True}

    def flaky_reset(child_session, child_run=None):
        if should_fail["flag"]:
            raise injected_error
        return real_reset(child_session, child_run)

    try:
        res = mailbox.reserve("d-q-1", [("c-q-1", "quarantine-child")])[0]
        worker = runner._launch_child(
            session, res, "Inspect source before quarantined reset.", mailbox, orchestration_id="o-q-1"
        )
        worker.release_start_gate()
        assert await asyncio.to_thread(child_entered.wait, 5.0)

        with patch.object(runner, "_reset_child_model_context", side_effect=flaky_reset):
            with pytest.raises(type(injected_error)):
                await asyncio.wait_for(
                    runner.abort_child_agent_run(worker.child_session.session_id),
                    timeout=5.0,
                )
            assert await asyncio.to_thread(worker.done_event.wait, 5.0)

        # Slot released even though child is quarantined!
        assert mailbox.snapshot().active == 0
        assert mailbox.snapshot().available == 2
        assert worker.child_run.lifecycle_state == "quarantined"

        # Single terminal result records reset failure.
        ready = mailbox.manager.inbox.take_ready()
        results = [item.payload for item in ready if item.payload.kind == "result"]
        assert len(results) == 1
        assert "Child context reset failed" in (results[0].error or "")

        # Redispatching the quarantined child returns child_busy (and releases its temporary reservation).
        from smolagents.models import ChatMessageToolCall, ChatMessageToolCallFunction

        redispatch_call = ChatMessageToolCall(
            id="c-q-2",
            type="function",
            function=ChatMessageToolCallFunction(
                name="dispatching_parallel_agent",
                arguments={
                    "child_id": "quarantine-child",
                    "task": "Retry quarantined child before retry reset.",
                },
            ),
        )
        step = ActionStep(step_number=2, timing=Timing(start_time=2.0, end_time=2.0))
        list(agent.process_tool_calls(ChatMessage(role="assistant", content="", tool_calls=[redispatch_call]), step))
        assert step.canonical_tool_results[0].status == "failed"
        assert "child_busy" in step.canonical_tool_results[0].content
        assert mailbox.snapshot().active == 0

        # Clearing fault and retrying abort_child_agent_run lifts quarantine cleanly.
        should_fail["flag"] = False
        with patch.object(runner, "_reset_child_model_context", side_effect=flaky_reset):
            retry_resp = await asyncio.wait_for(
                runner.abort_child_agent_run(worker.child_session.session_id),
                timeout=5.0,
            )
        assert retry_resp["status"] == "aborted"
        assert worker.child_run.lifecycle_state == "closed"
        _assert_no_leaks(runner)
    finally:
        runner._close_mailbox_run(mailbox, workers=agent._active_child_workers, cancel=True)
        await runner.shutdown()


@pytest.mark.asyncio
async def test_cleanup_after_max_steps(tmp_path):
    """Plan T8: exhausting max_steps cancels & joins owned children with no extra LLM step or leaked scopes."""
    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=2, max_steps=1)
    sid = str(uuid4())
    child_entered = threading.Event()
    llm_calls = {"n": 0}

    service = MagicMock(config=cfg, active_backend="sglang")
    service.get_stream_usage.return_value = {}

    def fake_chat(**kwargs):
        cur_sid = current_session_context.get() or ""
        if cur_sid == sid:
            llm_calls["n"] += 1
            text = _tc("qwen35-native", "dispatching_parallel_agent", {
                "child_id": "budget-child",
                "task": "Inspect source while manager hits max_steps.",
            })
        else:
            text = "unreachable"
        return iter([{"content": text}]) if kwargs.get("stream") else GenerationResult(text=text)

    service.chat.side_effect = fake_chat
    runner = AgentRunner(service, cfg, session_hub_runtime=SessionHubRuntime())

    async def slow_child(child_run, child_session):
        scope_id = child_session.begin_run()
        try:
            child_entered.set()
            while not child_session.check_aborted():
                await asyncio.sleep(0.01)
            return ""
        finally:
            child_session.finish_run(scope_id)

    runner._run_child_agent_to_final_report = slow_child
    try:
        stage = runner.stage_agent_request_admission(sid, "tool_calling", None, 0)
        result = await runner.run_sync(
            sid,
            "Hit max_steps with active child.",
            mode="tool_calling",
            admission_stage=stage,
            on_run_registered=lambda *_: None,
        )
        assert llm_calls["n"] == 1
        assert result["answer"] == ""
        _assert_no_leaks(runner)

        # Also verify _run_basic_sync cancellation waits for worker exit before releasing scope!
        sid2 = str(uuid4())
        worker_in_chat = threading.Event()
        release_worker = threading.Event()
        worker_exited = threading.Event()

        def blocking_chat(**kwargs):
            worker_in_chat.set()
            try:
                release_worker.wait(timeout=5.0)
                return GenerationResult(text="aborted")
            finally:
                worker_exited.set()

        service.chat.side_effect = blocking_chat
        stage2 = runner.stage_agent_request_admission(sid2, "tool_calling", None, 0)
        sync_task = asyncio.create_task(
            runner.run_sync(
                sid2,
                "Cancel sync task.",
                mode="tool_calling",
                admission_stage=stage2,
                on_run_registered=lambda *_: None,
            )
        )
        assert await asyncio.to_thread(worker_in_chat.wait, 5.0)
        sync_task.cancel()
        await asyncio.sleep(0.05)
        assert not sync_task.done()
        release_worker.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(sync_task, timeout=5.0)
        assert worker_exited.is_set()
        _assert_no_leaks(runner)
    finally:
        release_worker.set() if "release_worker" in locals() else None
        await runner.shutdown()


@pytest.mark.asyncio
async def test_closed_assignment_cannot_target_replacement(tmp_path):
    """Plan T8: a closed assignment_id returns assignment_closed and never delivers to replacement assignment."""
    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=2)
    sid = str(uuid4())
    release_second = threading.Event()
    second_entered = threading.Event()
    second_saw_stale_msg = {"seen": False}
    manager_step = {"n": 0}
    child_turn = {"n": 0}
    saved: dict[str, str] = {}

    service = MagicMock(config=cfg, active_backend="sglang")
    service.get_stream_usage.return_value = {}

    def fake_chat(**kwargs):
        cur_sid = current_session_context.get() or ""
        flat = _flatten_messages(kwargs.get("messages"))
        if cur_sid == sid:
            manager_step["n"] += 1
            if manager_step["n"] == 1:
                text = _tc("qwen35-native", "dispatching_parallel_agent", {
                    "child_id": "same-worker",
                    "task": "First assignment completes quickly.",
                })
            elif "first-assignment-done" in flat and "second_dispatched" not in saved:
                m_asgn = re.search(r"child=same-worker assignment=([^\s]+)", flat)
                assert m_asgn, flat
                saved["first_asgn"] = m_asgn.group(1)
                saved["second_dispatched"] = "yes"
                text = _tc("qwen35-native", "dispatching_parallel_agent", {
                    "child_id": "same-worker",
                    "task": "Second assignment replaces the closed one.",
                })
            elif "second_dispatched" in saved and "stale_sent" not in saved:
                assert second_entered.wait(timeout=5.0)
                saved["stale_sent"] = "yes"
                text = _tc("qwen35-native", "send_child_message", {
                    "assignment_id": saved["first_asgn"],
                    "message": "STALE_FOR_FIRST_ONLY",
                })
            elif "assignment_closed" in flat and not release_second.is_set():
                saved["got_closed"] = "yes"
                release_second.set()
                text = "Waiting for second assignment."
            elif "second-assignment-done" in flat:
                text = _tc("qwen35-native", "final_answer", {"answer": "replacement-isolated"})
            else:
                text = "Waiting."
        else:
            if "First assignment" in flat and child_turn["n"] == 0:
                child_turn["n"] = 1
                text = _tc("qwen35-native", "final_answer", {"answer": "first-assignment-done"})
            else:
                second_entered.set()
                release_second.wait(timeout=5.0)
                if "STALE_FOR_FIRST_ONLY" in flat:
                    second_saw_stale_msg["seen"] = True
                text = _tc("qwen35-native", "final_answer", {"answer": "second-assignment-done"})
        return iter([{"content": text}]) if kwargs.get("stream") else GenerationResult(text=text)

    service.chat.side_effect = fake_chat
    runner = AgentRunner(service, cfg, session_hub_runtime=SessionHubRuntime())
    try:
        stage = runner.stage_agent_request_admission(sid, "tool_calling", None, 0)
        result = await runner.run_sync(
            sid,
            "Verify closed assignment cannot hit replacement.",
            mode="tool_calling",
            admission_stage=stage,
            on_run_registered=lambda *_: None,
        )
        assert result["answer"] == "replacement-isolated"
        assert saved.get("got_closed") == "yes"
        assert second_saw_stale_msg["seen"] is False
        _assert_no_leaks(runner)
    finally:
        release_second.set()
        await runner.shutdown()


# ---------------------------------------------------------------------------
# Task 11 — Full end-to-end SPEC §1 scenario across protocols, entrypoints, providers
# ---------------------------------------------------------------------------


async def _run_round_trip_case(
    tmp_path,
    *,
    protocol: str,
    entry_mode: str,
    backend_provider: str,
):
    cfg = _make_config(
        tmp_path,
        protocol=protocol,
        limit=3,
        max_steps=16,
        backend_provider=backend_provider,
    )
    events_lock = threading.Lock()
    events_log: list[str] = []
    release_a = threading.Event()
    release_b_q = threading.Event()
    b_continued_event = threading.Event()
    release_b_reply_gate = threading.Event()
    release_c = threading.Event()
    release_b_final = threading.Event()
    c_started_event = threading.Event()
    recorded_requests: list[tuple[str, list, object]] = []
    result_order: list[str] = []
    delivery_counts: dict[str, int] = {}

    def record(tag: str) -> None:
        with events_lock:
            if tag not in events_log:
                events_log.append(tag)

    manager_state = {
        "step": 0,
        "c_dispatched": False,
        "b_replied": False,
        "b_released": False,
    }
    b_state = {"step": 0}
    manager_sid_holder: dict[str, str] = {}
    service = MagicMock(config=cfg, active_backend=backend_provider)
    service.get_stream_usage.return_value = {}

    def fake_chat(**kwargs):
        cur_sid = current_session_context.get() or ""
        msgs = list(kwargs.get("messages") or ())
        tools = kwargs.get("tools")
        flat = _flatten_messages(msgs)

        # First call without "-child-" belongs to the top-level manager session.
        if "-child-" not in cur_sid:
            manager_sid_holder.setdefault("sid", cur_sid)
            role_key = "manager"
        elif "reader-a" in cur_sid:
            role_key = "reader-a"
        elif "reader-b" in cur_sid:
            role_key = "reader-b"
        else:
            role_key = "reader-c"

        with events_lock:
            recorded_requests.append((role_key, msgs, tools))

        if role_key == "manager":
            manager_state["step"] += 1
            if manager_state["step"] == 1:
                text = _multi_tc(protocol, [
                    ("dispatching_parallel_agent", {
                        "child_id": "reader-a",
                        "task": "Inspect independent source A and return A-report.",
                    }),
                    ("dispatching_parallel_agent", {
                        "child_id": "reader-b",
                        "task": "Inspect independent source B, ask a question, read reply, return B-report.",
                    }),
                ])
            elif manager_state["step"] == 2:
                # Pause deterministically before A finishes so both providers share identical traces.
                release_a.set()
                text = "Waiting for reader-a."
            elif "A-report" in flat and not manager_state["c_dispatched"]:
                record("A-delivered")
                manager_state["c_dispatched"] = True
                text = _tc(protocol, "dispatching_parallel_agent", {
                    "child_id": "reader-c",
                    "task": "Inspect independent follow-up source C while B still runs.",
                })
            elif (
                manager_state["c_dispatched"]
                and not manager_state["b_replied"]
                and "Should I include legacy?" not in flat
            ):
                assert c_started_event.wait(timeout=5.0)
                release_b_q.set()
                text = "Waiting for reader-b question."
            elif "Should I include legacy?" in flat and not manager_state["b_replied"]:
                # Hold manager's reply until B has made its next request (non-blocking proof).
                assert b_continued_event.wait(timeout=5.0)
                m_asgn = re.search(r"child=reader-b assignment=([^\s]+)", flat)
                m_qid = re.search(
                    r'<agent_mailbox_message id="([^"]+)"[^>]*from="reader-b"[^>]*kind="question"',
                    flat,
                )
                assert m_asgn and m_qid, flat
                manager_state["b_replied"] = True
                record("manager-reply")
                text = _tc(protocol, "send_child_message", {
                    "assignment_id": m_asgn.group(1),
                    "message": "Yes include legacy.",
                    "reply_to": m_qid.group(1),
                })
            elif manager_state["b_replied"] and "C-report" not in flat:
                # By the time manager enters this step, send_child_message has already
                # executed and queued the reply in reader-b's inbox.
                release_b_reply_gate.set()
                release_c.set()
                text = "Waiting for reader-c."
            elif "C-report" in flat and not manager_state["b_released"]:
                manager_state["b_released"] = True
                record("B-released")
                release_b_final.set()
                text = "Waiting for reader-b final report."
            elif "A-report" in flat and "C-report" in flat and "B-report" in flat:
                text = _tc(protocol, "final_answer", {"answer": "FINAL_SYNTHESIS_ABC"})
            else:
                text = "Waiting for child mailbox updates."
        elif role_key == "reader-a":
            assert release_a.wait(timeout=5.0)
            text = _tc(protocol, "final_answer", {"answer": "A-report"})
        elif role_key == "reader-c":
            record("C-started")
            c_started_event.set()
            assert release_c.wait(timeout=5.0)
            text = _tc(protocol, "final_answer", {"answer": "C-report"})
        else:
            b_state["step"] += 1
            if b_state["step"] == 1:
                assert release_b_q.wait(timeout=5.0)
                record("B-question")
                text = _tc(protocol, "send_manager_message", {
                    "kind": "question",
                    "message": "Should I include legacy?",
                })
            elif b_state["step"] == 2:
                record("B-continued")
                b_continued_event.set()
                # Hold B until manager has issued its reply.
                assert release_b_reply_gate.wait(timeout=5.0)
                text = "Continuing work while waiting for reply."
            elif "Yes include legacy." in flat:
                assert release_b_final.wait(timeout=5.0)
                text = _tc(protocol, "final_answer", {"answer": "B-report"})
            else:
                assert release_b_final.wait(timeout=5.0)
                text = "Waiting for reply delivery."
        return iter([{"content": text}]) if kwargs.get("stream") else GenerationResult(text=text)

    service.chat.side_effect = fake_chat
    runner = AgentRunner(service, cfg, session_hub_runtime=SessionHubRuntime())
    public_answers: list[str] = []

    try:
        if entry_mode == "sync":
            sid = str(uuid4())
            stage = runner.stage_agent_request_admission(sid, "tool_calling", None, 0)
            res = await runner.run_sync(
                sid,
                "Coordinate A, B, and C round trip.",
                mode="tool_calling",
                admission_stage=stage,
                on_run_registered=lambda *_: None,
            )
            if res.get("answer"):
                public_answers.append(res["answer"])
        elif entry_mode == "stream":
            sid = str(uuid4())
            stage = runner.stage_agent_request_admission(sid, "tool_calling", None, 0)
            async for chunk in runner.run_stream(
                sid,
                "Coordinate A, B, and C round trip.",
                mode="tool_calling",
                admission_stage=stage,
                on_run_registered=lambda *_: None,
            ):
                if chunk.startswith("data: "):
                    payload = json.loads(chunk[6:])
                    if payload.get("type") == "content" and payload.get("content"):
                        public_answers.append(payload["content"])
        else:
            executor = CycleExecutor(
                agent_runner=runner,
                camera_service=None,
                max_depth=5,
                max_duration=60,
            )
            try:
                record_run = executor.ensure_run(
                    CycleStartRequest(
                        cycle_run_id=f"rt-{protocol}-{backend_provider}-{uuid4().hex[:6]}",
                        steps=[CycleStepRequest(type="message", message="Coordinate A, B, and C round trip.")],
                        agent_mode=True,
                        show_agent_steps=True,
                    )
                )
                await asyncio.wait_for(record_run.producer_task, 15.0)
                for _, entry in record_run.hub.records:
                    if entry.payload.get("type") == "llm_done" and entry.payload.get("content"):
                        public_answers.append(entry.payload["content"])
            finally:
                await executor.shutdown()

        mgr_sid = manager_sid_holder["sid"]
        mgr_session = runner.sessions.get(mgr_sid)
        assert mgr_session is not None
        last_cap = None
        for step in mgr_session.agent.memory.steps:
            if isinstance(step, AgentMessageStep):
                delivery_counts[step.envelope.message_id] = (
                    delivery_counts.get(step.envelope.message_id, 0) + 1
                )
                if step.envelope.kind == "result":
                    result_order.append(step.envelope.sender)
                if step.capacity_snapshot is not None:
                    last_cap = step.capacity_snapshot

        assert events_log.index("B-question") < events_log.index("B-continued") < events_log.index("manager-reply")
        assert events_log.index("A-delivered") < events_log.index("C-started") < events_log.index("B-released")
        assert result_order == ["reader-a", "reader-c", "reader-b"]
        assert last_cap is not None
        final_capacity = (last_cap.active, last_cap.completed)
        assert final_capacity == (0, 3)
        assert len(public_answers) == 1 and public_answers[0] == "FINAL_SYNTHESIS_ABC"
        assert delivery_counts and all(count == 1 for count in delivery_counts.values())
        _assert_no_leaks(runner)
        return recorded_requests
    finally:
        release_a.set()
        release_b_q.set()
        release_b_reply_gate.set()
        b_continued_event.set()
        c_started_event.set()
        release_c.set()
        release_b_final.set()
        await runner.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["legacy_text", "qwen35-native"])
@pytest.mark.parametrize("entry_mode", ["sync", "stream", "cycle"])
async def test_two_way_manager_child_round_trip(tmp_path, protocol, entry_mode):
    """Plan T11: full SPEC §1 two-way round trip across protocols, sync/stream/Cycle, and mocked SGLang/vLLM parity."""
    sglang_reqs = await _run_round_trip_case(
        tmp_path / "sglang",
        protocol=protocol,
        entry_mode=entry_mode,
        backend_provider="sglang",
    )
    vllm_reqs = await _run_round_trip_case(
        tmp_path / "vllm",
        protocol=protocol,
        entry_mode=entry_mode,
        backend_provider="vllm",
    )

    # Mocked SGLang vs vLLM provider parity within each protocol:
    # same tool schema lists and same canonical message role sequences for first manager & child requests.
    sglang_mgr_tools = next(tools for role, _, tools in sglang_reqs if role == "manager")
    vllm_mgr_tools = next(tools for role, _, tools in vllm_reqs if role == "manager")
    assert sglang_mgr_tools == vllm_mgr_tools

    sglang_child_tools = next(tools for role, _, tools in sglang_reqs if role == "reader-b")
    vllm_child_tools = next(tools for role, _, tools in vllm_reqs if role == "reader-b")
    assert sglang_child_tools == vllm_child_tools

    sglang_mgr_roles = [
        [getattr(m, "role", None) for m in msgs]
        for role, msgs, _ in sglang_reqs
        if role == "manager"
    ]
    vllm_mgr_roles = [
        [getattr(m, "role", None) for m in msgs]
        for role, msgs, _ in vllm_reqs
        if role == "manager"
    ]
    assert sglang_mgr_roles[0] == vllm_mgr_roles[0]
    assert sglang_mgr_roles[-1] == vllm_mgr_roles[-1]


# ---------------------------------------------------------------------------
# Post-Audit Regression Suite (CRITICAL-1..LOW-13)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_turn_same_session_delivers_reports_downlink_and_async_tools(tmp_path):
    """Audit CRITICAL-1: Turn 2 on the same session delivers child reports, reused-child downlink, and bg_1 async tools."""
    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=2, async_enabled=True)
    sid = str(uuid4())
    turn = {"n": 0}
    mgr_step = {"n": 0}
    child_step = {"n": 0}
    child_received_turn2_instruction = threading.Event()
    turn2_instr_sent = threading.Event()
    turn1_instr_sent = threading.Event()
    tool_gate = threading.Event()
    tool_started = threading.Event()
    tool_gate.set()

    service = MagicMock(config=cfg, active_backend="sglang")
    service.get_stream_usage.return_value = {}

    def fake_chat(**kwargs):
        cur_sid = current_session_context.get() or ""
        flat = _flatten_messages(kwargs.get("messages"))
        if cur_sid == sid:
            mgr_step["n"] += 1
            t = turn["n"]
            if t == 1:
                if mgr_step["n"] == 1:
                    text = _multi_tc("qwen35-native", [
                        ("dispatching_parallel_agent", {
                            "child_id": "reused-worker",
                            "task": "Turn 1: wait for instruction and return TURN1_CHILD_REPORT.",
                        }),
                        ("exec_command", {"command": "turn1-cmd", "timeout": 120}),
                    ])
                elif not turn1_instr_sent.is_set():
                    m_asgn = re.search(r"child=reused-worker assignment=([^\s]+)", flat)
                    assert m_asgn, flat
                    turn1_instr_sent.set()
                    text = _tc("qwen35-native", "send_child_message", {
                        "assignment_id": m_asgn.group(1),
                        "message": "TURN1_DOWNLINK_INSTR",
                    })
                elif "TURN1_CHILD_REPORT" in flat and "async-output:turn1-cmd" in flat:
                    text = _tc("qwen35-native", "final_answer", {"answer": "TURN1_FINAL_OK"})
                else:
                    text = "Waiting for Turn 1 completions."
            else:
                if mgr_step["n"] == 1:
                    text = _multi_tc("qwen35-native", [
                        ("dispatching_parallel_agent", {
                            "child_id": "reused-worker",
                            "task": "Turn 2: wait for instruction and return TURN2_CHILD_REPORT.",
                        }),
                        ("exec_command", {"command": "turn2-cmd", "timeout": 120}),
                    ])
                elif not turn2_instr_sent.is_set():
                    # Grab the latest assignment_id for reused-worker.
                    matches = re.findall(r"child=reused-worker assignment=([^\s]+)", flat)
                    assert len(matches) >= 2, flat
                    turn2_instr_sent.set()
                    text = _tc("qwen35-native", "send_child_message", {
                        "assignment_id": matches[-1],
                        "message": "TURN2_DOWNLINK_INSTR",
                    })
                elif "TURN2_CHILD_REPORT" in flat and "async-output:turn2-cmd" in flat:
                    text = _tc("qwen35-native", "final_answer", {"answer": "TURN2_FINAL_OK"})
                else:
                    text = "Waiting for Turn 2 completions."
        else:
            child_step["n"] += 1
            if turn["n"] == 1:
                if "TURN1_DOWNLINK_INSTR" in flat:
                    text = _tc("qwen35-native", "final_answer", {"answer": "TURN1_CHILD_REPORT"})
                else:
                    assert turn1_instr_sent.wait(timeout=5.0)
                    time.sleep(0.03)
                    text = "Waiting for Turn 1 downlink."
            else:
                if "TURN2_DOWNLINK_INSTR" in flat:
                    child_received_turn2_instruction.set()
                    text = _tc("qwen35-native", "final_answer", {"answer": "TURN2_CHILD_REPORT"})
                else:
                    assert turn2_instr_sent.wait(timeout=5.0)
                    time.sleep(0.03)
                    text = "Waiting for Turn 2 downlink."
        return iter([{"content": text}]) if kwargs.get("stream") else GenerationResult(text=text)

    service.chat.side_effect = fake_chat
    runner = AgentRunner(service, cfg, session_hub_runtime=SessionHubRuntime())
    async_tool = _GatedAsyncTool(tool_started, tool_gate)
    real_build = runner._build_profile_agent

    def patched_build(profile_name, *args, **kwargs):
        agent = real_build(profile_name, *args, **kwargs)
        if profile_name == "manager_agent":
            agent.tools["exec_command"] = async_tool
        return agent

    try:
        with patch.object(runner, "_build_profile_agent", side_effect=patched_build):
            turn["n"] = 1
            mgr_step["n"] = 0
            stage1 = runner.stage_agent_request_admission(sid, "tool_calling", None, 0)
            res1 = await runner.run_sync(
                sid,
                "Execute Turn 1.",
                mode="tool_calling",
                admission_stage=stage1,
                on_run_registered=lambda *_: None,
            )
            assert res1["answer"] == "TURN1_FINAL_OK"

            turn["n"] = 2
            mgr_step["n"] = 0
            stage2 = runner.stage_agent_request_admission(sid, "tool_calling", None, 0)
            res2 = await runner.run_sync(
                sid,
                "Execute Turn 2 on same session.",
                mode="tool_calling",
                admission_stage=stage2,
                on_run_registered=lambda *_: None,
            )
            assert res2["answer"] == "TURN2_FINAL_OK"
            assert child_received_turn2_instruction.is_set()

        session = runner.sessions.get(sid)
        assert session is not None
        mail_ids = [
            s.envelope.message_id
            for s in session.agent.memory.steps
            if isinstance(s, AgentMessageStep)
        ]
        assert len(mail_ids) == len(set(mail_ids)) >= 2
        _assert_no_leaks(runner)
    finally:
        turn1_instr_sent.set()
        turn2_instr_sent.set()
        tool_gate.set()
        await runner.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("abort_after_closed", [False, True])
async def test_abort_landing_during_failed_child_settlement_never_bricks_child(
    tmp_path, abort_after_closed
):
    """Audit CRITICAL-2: abort landing during _settle_child_worker of a failed child never bricks child_id."""
    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=2)
    runner = AgentRunner(
        MagicMock(config=cfg, active_backend="sglang"),
        cfg,
        session_hub_runtime=SessionHubRuntime(),
    )
    sid = str(uuid4())
    session = AgentSession(
        session_id=sid,
        agent=MagicMock(),
        mode="tool_calling",
        capability=build_session_capability(cfg, session_id=sid, mode="tool_calling"),
        tool_protocol="qwen35-native",
        current_agent_name="manager_agent",
        tool_configuration_snapshot=runner.default_tool_configuration_snapshot,
    )
    runner.sessions.put(session)
    mailbox = AgentMailbox(owner=session, run_id="toctou-run", limit=2, config=cfg.agent.mailbox)
    session._active_mailbox = mailbox

    pause_point_reached = threading.Event()
    release_supervisor = threading.Event()

    async def failing_child(child_run, child_session):
        raise RuntimeError("deterministic child failure")

    runner._run_child_agent_to_final_report = failing_child
    real_transition = runner._begin_owner_settlement_transition

    def gated_transition(child_run):
        if not abort_after_closed:
            pause_point_reached.set()
            release_supervisor.wait(timeout=5.0)
            return real_transition(child_run)
        needs_reset = real_transition(child_run)
        pause_point_reached.set()
        release_supervisor.wait(timeout=5.0)
        return needs_reset

    try:
        res = mailbox.reserve("d-toctou-1", [("c-1", "resilient-child")])[0]
        with patch.object(runner, "_begin_owner_settlement_transition", side_effect=gated_transition):
            worker = runner._launch_child(
                session, res, "Fail deterministically during settlement.", mailbox, orchestration_id="o-1"
            )
            worker.release_start_gate()
            assert await asyncio.to_thread(pause_point_reached.wait, 5.0)

            abort_task = asyncio.create_task(
                runner.abort_child_agent_run(worker.child_session.session_id)
            )
            await asyncio.sleep(0.05)
            release_supervisor.set()
            abort_resp = await asyncio.wait_for(abort_task, timeout=5.0)
            assert await asyncio.to_thread(worker.done_event.wait, 5.0)

        if abort_after_closed:
            assert abort_resp["status"] == "already_terminal"
        else:
            assert abort_resp["status"] == "aborted"

        assert worker.child_run.lifecycle_state == "closed"
        assert worker.child_run.explicit_abort_requested is False
        assert worker.child_run.abort_reason is None

        # Redispatching the same child_id MUST succeed (never permanently bricked!).
        res2 = mailbox.reserve("d-toctou-2", [("c-2", "resilient-child")])[0]
        assert res2.status == "reserved"
        runner._run_child_agent_to_final_report = MagicMock(
            side_effect=lambda cr, cs: asyncio.sleep(0, result="recovered-after-race")
        )
        worker2 = runner._launch_child(
            session, res2, "Verify child name is still dispatchable.", mailbox, orchestration_id="o-2"
        )
        worker2.release_start_gate()
        assert await asyncio.to_thread(worker2.done_event.wait, 5.0)
        assert worker2.outcome is not None and worker2.outcome.status == "completed"
        _assert_no_leaks(runner)
    finally:
        release_supervisor.set()
        runner._close_mailbox_run(mailbox, cancel=True)
        await runner.shutdown()


@pytest.mark.asyncio
async def test_concurrent_quarantined_abort_retries_reset_once_and_never_hit_replacement(tmp_path):
    """Audit HIGH-5 + replacement-abort race: concurrent retries reset once; stale abort never hits replacement."""
    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=2)
    runner = AgentRunner(
        MagicMock(config=cfg, active_backend="sglang"),
        cfg,
        session_hub_runtime=SessionHubRuntime(),
    )
    sid = str(uuid4())
    session = AgentSession(
        session_id=sid,
        agent=MagicMock(),
        mode="tool_calling",
        capability=build_session_capability(cfg, session_id=sid, mode="tool_calling"),
        tool_protocol="qwen35-native",
        current_agent_name="manager_agent",
        tool_configuration_snapshot=runner.default_tool_configuration_snapshot,
    )
    runner.sessions.put(session)
    mailbox = AgentMailbox(owner=session, run_id="quarantine-race", limit=2, config=cfg.agent.mailbox)
    session._active_mailbox = mailbox

    child_entered = threading.Event()
    fail_first_reset = {"flag": True}
    reset_calls = {"count": 0}
    real_reset = runner._reset_child_model_context

    async def gated_child(child_run, child_session):
        scope_id = child_session.begin_run()
        try:
            child_entered.set()
            while not child_session.check_aborted():
                await asyncio.sleep(0.01)
            return ""
        finally:
            child_session.finish_run(scope_id)

    def tracked_reset(child_session, child_run=None):
        if fail_first_reset["flag"]:
            fail_first_reset["flag"] = False
            raise SessionBusyError(child_session.session_id)
        reset_calls["count"] += 1
        time.sleep(0.05)
        return real_reset(child_session, child_run)

    runner._run_child_agent_to_final_report = gated_child
    try:
        res = mailbox.reserve("d-qr-1", [("c-qr-1", "qr-child")])[0]
        worker = runner._launch_child(
            session, res, "Quarantine then concurrently retry.", mailbox, orchestration_id="o-qr-1"
        )
        worker.release_start_gate()
        assert await asyncio.to_thread(child_entered.wait, 5.0)
        child_run_id = worker.child_session.session_id

        with patch.object(runner, "_reset_child_model_context", side_effect=tracked_reset):
            with pytest.raises(SessionBusyError):
                await asyncio.wait_for(runner.abort_child_agent_run(child_run_id), timeout=5.0)
            assert await asyncio.to_thread(worker.done_event.wait, 5.0)
            assert worker.child_run.lifecycle_state == "quarantined"

            # Verify threaded concurrent quarantine retry when Caller 1 is mid-reset and FAILS again:
            # Caller 2 must block until Caller 1 finishes resetting and observe the SessionBusyError
            # rather than returning already_terminal prematurely!
            in_retry_reset = threading.Event()
            release_retry_reset = threading.Event()

            def failing_gated_retry_reset(child_session, child_run=None):
                in_retry_reset.set()
                release_retry_reset.wait(timeout=5.0)
                raise SessionBusyError(child_session.session_id)

            caller1_errors: list[BaseException] = []
            caller2_results: list[object] = []

            def run_caller1():
                try:
                    asyncio.run(runner.abort_child_agent_run(child_run_id))
                except BaseException as exc:
                    caller1_errors.append(exc)

            with patch.object(
                runner, "_reset_child_model_context", side_effect=failing_gated_retry_reset
            ):
                t1 = threading.Thread(target=run_caller1, daemon=True)
                t1.start()
                assert await asyncio.to_thread(in_retry_reset.wait, 5.0)

                caller2_task = asyncio.create_task(runner.abort_child_agent_run(child_run_id))
                await asyncio.sleep(0.05)
                assert not caller2_task.done(), "Caller 2 returned before Caller 1 exited resetting!"

                release_retry_reset.set()
                t1.join(timeout=5.0)
                assert len(caller1_errors) == 1 and isinstance(caller1_errors[0], SessionBusyError)
                with pytest.raises(SessionBusyError):
                    caller2_results.append(await asyncio.wait_for(caller2_task, timeout=5.0))
                assert worker.child_run.lifecycle_state == "quarantined"

            # Now fire two concurrent succeeding retries on the quarantined child.
            r1, r2 = await asyncio.gather(
                runner.abort_child_agent_run(child_run_id),
                runner.abort_child_agent_run(child_run_id),
            )

        assert reset_calls["count"] == 1
        assert {r1["status"], r2["status"]} == {"aborted", "already_terminal"}

        # Launch a replacement run on the same child_id and fire a stale abort with old dispatch_id.
        replacement_entered = threading.Event()
        release_replacement = threading.Event()

        async def replacement_child(child_run, child_session):
            replacement_entered.set()
            await asyncio.to_thread(release_replacement.wait, 5.0)
            return "replacement-intact"

        runner._run_child_agent_to_final_report = replacement_child
        res2 = mailbox.reserve("d-qr-2", [("c-qr-2", "qr-child")])[0]
        worker2 = runner._launch_child(
            session, res2, "Replacement run must not be aborted by stale dispatch.", mailbox, orchestration_id="o-qr-2"
        )
        worker2.release_start_gate()
        assert await asyncio.to_thread(replacement_entered.wait, 5.0)

        stale_resp = await runner.abort_child_agent_run(
            child_run_id, expected_dispatch_id="d-qr-1", expected_call_id="c-qr-1"
        )
        assert stale_resp["status"] == "already_terminal"
        assert stale_resp["reason"] == "dispatch_superseded"
        assert worker2.child_session.check_aborted() is False

        release_replacement.set()
        assert await asyncio.to_thread(worker2.done_event.wait, 5.0)
        assert worker2.outcome is not None and worker2.outcome.status == "completed"
        _assert_no_leaks(runner)
    finally:
        if "release_replacement" in locals():
            release_replacement.set()
        runner._close_mailbox_run(mailbox, cancel=True)
        await runner.shutdown()


@pytest.mark.asyncio
async def test_decision_capacity_ignores_prior_completion_duplicate_preflight_and_mid_stage_stop(tmp_path):
    """Audit HIGH-3 + MEDIUM-7 + MEDIUM-11: frozen step capacity, duplicate+invalid preflight, clean mid-stage stop."""
    from smolagents.models import ChatMessageToolCall, ChatMessageToolCallFunction

    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=2)
    runner = AgentRunner(
        MagicMock(config=cfg, active_backend="sglang"),
        cfg,
        session_hub_runtime=SessionHubRuntime(),
    )
    sid = str(uuid4())
    session = AgentSession(
        session_id=sid,
        agent=None,
        mode="tool_calling",
        capability=build_session_capability(cfg, session_id=sid, mode="tool_calling"),
        tool_protocol="qwen35-native",
        current_agent_name="manager_agent",
        tool_configuration_snapshot=runner.default_tool_configuration_snapshot,
    )
    runner.sessions.put(session)
    agent = runner._build_profile_agent("manager_agent", session=session)
    session.agent = session.active_agent = agent
    mailbox = AgentMailbox(owner=session, run_id="cap-freeze-run", limit=2, config=cfg.agent.mailbox)
    agent._active_mailbox = mailbox
    agent._active_mailbox_endpoint = mailbox.manager
    agent._assignments_pending_receipt = set()
    agent._assignment_receipt_recorded = set()
    agent._assignment_progress = {}
    agent._dispatch_groups = {}
    agent._active_child_workers = {}
    session._active_mailbox = mailbox

    a_entered = threading.Event()
    release_a = threading.Event()
    a_settled = threading.Event()
    release_b = threading.Event()

    async def scripted_child(child_run, child_session):
        if child_run.child_name == "prior-a":
            a_entered.set()
            await asyncio.to_thread(release_a.wait, 5.0)
            return "prior-a-report"
        await asyncio.to_thread(release_b.wait, 5.0)
        return f"report-{child_run.child_name}"

    runner._run_child_agent_to_final_report = scripted_child

    try:
        # 1. Step 1: start prior-a (uses 1 of 2 slots).
        step1 = ActionStep(step_number=1, timing=Timing(start_time=1.0, end_time=1.0))
        c_a = ChatMessageToolCall(
            id="c-a",
            type="function",
            function=ChatMessageToolCallFunction(
                name="dispatching_parallel_agent",
                arguments={"child_id": "prior-a", "task": "Run prior-a across step boundary."},
            ),
        )
        list(agent.process_tool_calls(ChatMessage(role="assistant", content="", tool_calls=[c_a]), step1))
        assert await asyncio.to_thread(a_entered.wait, 5.0)
        worker_a = next(iter(agent._active_child_workers.values()))

        # 2. Step 2: dispatch [child-b, child-c, child-d]. While _launch_child("child-b") runs,
        #    prior-a completes and settles! Step 2 receipts must NOT leak prior-a's completion.
        real_launch = runner._launch_child

        def launch_while_a_finishes(mgr_sess, res, task, mb, **kwargs):
            if res.child_id == "child-b":
                release_a.set()
                assert worker_a.done_event.wait(timeout=5.0)
                a_settled.set()
            return real_launch(mgr_sess, res, task, mb, **kwargs)

        step2 = ActionStep(step_number=2, timing=Timing(start_time=2.0, end_time=2.0))
        step2_calls = [
            ChatMessageToolCall(
                id=f"c-{name}",
                type="function",
                function=ChatMessageToolCallFunction(
                    name="dispatching_parallel_agent",
                    arguments={"child_id": name, "task": f"Inspect independent source {name} carefully."},
                ),
            )
            for name in ("child-b", "child-c", "child-d")
        ]
        with patch.object(runner, "_launch_child", side_effect=launch_while_a_finishes):
            list(agent.process_tool_calls(ChatMessage(role="assistant", content="", tool_calls=step2_calls), step2))

        assert a_settled.is_set()
        receipts = step2.canonical_tool_results
        assert [r.status for r in receipts] == ["running", "skipped", "skipped"]
        # Non-last skipped child-c MUST still include limit=2 available=0 and no summary line!
        assert "limit=2 available=0" in receipts[1].content
        assert "Agent capacity:" not in receipts[1].content
        # Last skipped child-d MUST include limit=2 available=0 AND frozen decision capacity (completed=0, active=2/2)!
        assert "limit=2 available=0" in receipts[2].content
        assert "Agent capacity: active=2/2" in receipts[2].content
        assert "completed=0" in receipts[2].content

        release_b.set()
        for w in list(agent._active_child_workers.values()):
            assert await asyncio.to_thread(w.done_event.wait, 5.0)

        # 3. MEDIUM-7: duplicate child_id where one sibling has an invalid short task -> BOTH fail, 0 launched!
        step3 = ActionStep(step_number=3, timing=Timing(start_time=3.0, end_time=3.0))
        dup_calls = [
            ChatMessageToolCall(
                id="dup-1",
                type="function",
                function=ChatMessageToolCallFunction(
                    name="dispatching_parallel_agent",
                    arguments={"child_id": "dup-child", "task": "short"},
                ),
            ),
            ChatMessageToolCall(
                id="dup-2",
                type="function",
                function=ChatMessageToolCallFunction(
                    name="dispatching_parallel_agent",
                    arguments={"child_id": "dup-child", "task": "Valid detailed task briefing for dup-child."},
                ),
            ),
        ]
        list(agent.process_tool_calls(ChatMessage(role="assistant", content="", tool_calls=dup_calls), step3))
        assert [r.status for r in step3.canonical_tool_results] == ["failed", "failed"]
        assert all("duplicate_child_id" in r.content for r in step3.canonical_tool_results)
        assert "rejected=2" in step3.canonical_tool_results[-1].content
        assert (sid, "dup-child") not in runner.child_agent_sessions_by_key

        # 4. MEDIUM-11: Stop arrives mid-_process_dispatch_stage -> second reserved child never writes to Hub!
        stop_calls = [
            ChatMessageToolCall(
                id="stop-1",
                type="function",
                function=ChatMessageToolCallFunction(
                    name="dispatching_parallel_agent",
                    arguments={"child_id": "stop-first", "task": "First child triggers stop during stage."},
                ),
            ),
            ChatMessageToolCall(
                id="stop-2",
                type="function",
                function=ChatMessageToolCallFunction(
                    name="dispatching_parallel_agent",
                    arguments={"child_id": "stop-second", "task": "Second child must never touch child Hub."},
                ),
            ),
        ]

        def launch_and_stop(mgr_sess, res, task, mb, **kwargs):
            worker = real_launch(mgr_sess, res, task, mb, **kwargs)
            if res.child_id == "stop-first":
                runner.abort_session(sid)
            return worker

        step4 = ActionStep(step_number=4, timing=Timing(start_time=4.0, end_time=4.0))
        with patch.object(runner, "_launch_child", side_effect=launch_and_stop):
            list(agent.process_tool_calls(ChatMessage(role="assistant", content="", tool_calls=stop_calls), step4))

        assert step4.canonical_tool_results[1].status == "failed"
        assert "run_closed" in step4.canonical_tool_results[1].content
        assert (sid, "stop-second") not in runner.child_agent_sessions_by_key
    finally:
        release_a.set()
        release_b.set()
        runner._close_mailbox_run(mailbox, workers=agent._active_child_workers, cancel=True)
        await runner.shutdown()


@pytest.mark.asyncio
async def test_post_try_finalize_error_settles_child_failed_and_reopens_manager(tmp_path):
    """Audit HIGH-4: child final_answer error settles failed immediately; manager validation error reopens & recovers."""
    from smolagents.utils import AgentExecutionError

    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=2, max_steps=6)
    sid = str(uuid4())
    mgr_calls = {"n": 0}
    child_calls = {"n": 0}
    manager_saw_validation_error = {"seen": False}

    service = MagicMock(config=cfg, active_backend="sglang")
    service.get_stream_usage.return_value = {}

    def fake_chat(**kwargs):
        cur_sid = current_session_context.get() or ""
        flat = _flatten_messages(kwargs.get("messages"))
        if cur_sid == sid:
            mgr_calls["n"] += 1
            if mgr_calls["n"] == 1:
                text = _tc("qwen35-native", "dispatching_parallel_agent", {
                    "child_id": "bad-final-child",
                    "task": "Attempt final_answer that fails post-try_finalize.",
                })
            elif 'from="bad-final-child"' in flat and 'status="failed"' in flat:
                if "Final answer validation failed" in flat:
                    manager_saw_validation_error["seen"] = True
                    text = _tc("qwen35-native", "final_answer", {"answer": "VALID_MANAGER_ANSWER"})
                else:
                    text = _tc("qwen35-native", "final_answer", {"answer": "REJECT_ONCE"})
            else:
                text = "Waiting for bad-final-child."
        else:
            child_calls["n"] += 1
            text = _tc("qwen35-native", "final_answer", {"answer": "child-answer-triggers-error"})
        return iter([{"content": text}]) if kwargs.get("stream") else GenerationResult(text=text)

    service.chat.side_effect = fake_chat
    runner = AgentRunner(service, cfg, session_hub_runtime=SessionHubRuntime())
    real_build = runner._build_profile_agent

    def patched_build(profile_name, *args, **kwargs):
        agent = real_build(profile_name, *args, **kwargs)
        sess = kwargs.get("session")
        if profile_name == "basic_agent" and sess is not None and sess.is_child_context:
            real_exec = agent.execute_tool_call

            def fail_final_answer(tool_name, arguments):
                if tool_name == "final_answer":
                    raise AgentExecutionError("injected child final_answer crash", agent.logger)
                return real_exec(tool_name, arguments)

            agent.execute_tool_call = fail_final_answer  # type: ignore[method-assign]
        elif profile_name == "manager_agent":
            def check_once(answer, _memory):
                if answer == "REJECT_ONCE":
                    raise ValueError("must not return REJECT_ONCE")
                return True

            agent.final_answer_checks = [check_once]
        return agent

    try:
        with patch.object(runner, "_build_profile_agent", side_effect=patched_build):
            stage = runner.stage_agent_request_admission(sid, "tool_calling", None, 0)
            result = await runner.run_sync(
                sid,
                "Test post-try_finalize error handling.",
                mode="tool_calling",
                admission_stage=stage,
                on_run_registered=lambda *_: None,
            )

        # Child failed immediately on step 1 (did NOT loop to max_steps with [final_answer blocked]!).
        assert child_calls["n"] == 1
        assert manager_saw_validation_error["seen"] is True
        assert result["answer"] == "VALID_MANAGER_ANSWER"
        _assert_no_leaks(runner)
    finally:
        await runner.shutdown()


@pytest.mark.asyncio
async def test_stop_racing_completed_child_final_answer_preserves_completed_outcome(tmp_path):
    """Audit HIGH-6: abort arriving right after child FinalAnswerStep does not overwrite completed -> aborted."""
    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=2)
    sid = str(uuid4())
    service = MagicMock(config=cfg, active_backend="sglang")
    service.get_stream_usage.return_value = {}

    def fake_chat(**kwargs):
        text = _tc("qwen35-native", "final_answer", {"answer": "VERIFIED_COMPLETED_REPORT"})
        return iter([{"content": text}]) if kwargs.get("stream") else GenerationResult(text=text)

    service.chat.side_effect = fake_chat
    runner = AgentRunner(service, cfg, session_hub_runtime=SessionHubRuntime())
    session = AgentSession(
        session_id=sid,
        agent=MagicMock(),
        mode="tool_calling",
        capability=build_session_capability(cfg, session_id=sid, mode="tool_calling"),
        tool_protocol="qwen35-native",
        current_agent_name="manager_agent",
        tool_configuration_snapshot=runner.default_tool_configuration_snapshot,
    )
    runner.sessions.put(session)
    mailbox = AgentMailbox(owner=session, run_id="race-complete", limit=2, config=cfg.agent.mailbox)
    session._active_mailbox = mailbox

    try:
        res = mailbox.reserve("d-rc-1", [("c-rc-1", "fast-completer")])[0]
        child_run = runner._admit_child(
            session,
            "fast-completer",
            "Complete immediately and verify abort race preserves completion.",
            turn_dispatch_id="d-rc-1",
            call_id="c-rc-1",
            assignment_id=res.assignment_id,
            orchestration_id="o-rc-1",
        )
        child_ep = mailbox.activate(res.assignment_id, child_run)
        child_run.mailbox_endpoint = child_ep
        child_session = child_run.child_session_identity
        assert child_session is not None

        # Inject session.abort() right after the first "content" SSE frame is yielded by _run_basic_stream!
        real_basic_stream = runner._run_basic_stream

        async def racing_basic_stream(sess, *args, **kwargs):
            async for frame in real_basic_stream(sess, *args, **kwargs):
                yield frame
                if '"type": "content"' in frame:
                    sess.abort()

        with patch.object(runner, "_run_basic_stream", side_effect=racing_basic_stream):
            outcome = await runner._execute_admitted_child(child_run, manager_session=session)

        assert outcome.status == "completed"
        assert outcome.final_report == "VERIFIED_COMPLETED_REPORT"
        assert child_run.status == "completed"
        _assert_no_leaks(runner)
    finally:
        runner._close_mailbox_run(mailbox, cancel=True)
        await runner.shutdown()


@pytest.mark.asyncio
async def test_error_text_sanitizes_internal_session_ids_and_answer_now_wakes_mailbox(tmp_path):
    """Audit MEDIUM-9 + LOW-12 + LOW-13: internal IDs never leak to manager; answer_now wakes waiter; hygiene cleared."""
    cfg = _make_config(tmp_path, protocol="qwen35-native", limit=2)
    runner = AgentRunner(
        MagicMock(config=cfg, active_backend="sglang"),
        cfg,
        session_hub_runtime=SessionHubRuntime(),
    )
    sid = str(uuid4())
    session = AgentSession(
        session_id=sid,
        agent=MagicMock(),
        mode="tool_calling",
        capability=build_session_capability(cfg, session_id=sid, mode="tool_calling"),
        tool_protocol="qwen35-native",
        current_agent_name="manager_agent",
        tool_configuration_snapshot=runner.default_tool_configuration_snapshot,
    )
    runner.sessions.put(session)
    mailbox = AgentMailbox(owner=session, run_id="sanitize-run", limit=2, config=cfg.agent.mailbox)
    session._active_mailbox = mailbox

    child_entered = threading.Event()

    async def gated_child(child_run, child_session):
        scope_id = child_session.begin_run()
        try:
            child_entered.set()
            while not child_session.check_aborted():
                await asyncio.sleep(0.01)
            return ""
        finally:
            child_session.finish_run(scope_id)

    runner._run_child_agent_to_final_report = gated_child
    try:
        res = mailbox.reserve("d-san-1", [("c-san-1", "sanitized-child")])[0]
        worker = runner._launch_child(
            session, res, "Trigger reset failure embedding internal session ID.", mailbox, orchestration_id="o-san-1"
        )
        worker.release_start_gate()
        assert await asyncio.to_thread(child_entered.wait, 5.0)
        internal_child_id = worker.child_session.session_id

        with patch.object(
            runner,
            "_reset_child_model_context",
            side_effect=SessionBusyError(internal_child_id),
        ):
            with pytest.raises(SessionBusyError):
                await asyncio.wait_for(runner.abort_child_agent_run(internal_child_id), timeout=5.0)
            assert await asyncio.to_thread(worker.done_event.wait, 5.0)

        ready = mailbox.manager.inbox.take_ready()
        result_env = next(item.payload for item in ready if item.payload.kind == "result")
        assert internal_child_id not in (result_env.error or "")
        assert internal_child_id not in result_env.body
        assert sid not in (result_env.error or "")
        assert "sanitized-child" in (result_env.error or "")

        # LOW-12: answer_now_session wakes a manager waiting in inbox.wait().
        mailbox2 = AgentMailbox(owner=session, run_id="answer-now-wake", limit=2, config=cfg.agent.mailbox)
        res_w = mailbox2.reserve("d-an-1", [("c-an-1", "wait-child")])[0]
        mailbox2.activate(res_w.assignment_id, SimpleNamespace(name="wait-child"))
        session._active_mailbox = mailbox2
        woke = threading.Event()

        def waiter():
            mailbox2.manager.inbox.wait(check_abort=session.check_answer_now, poll_interval=5.0)
            woke.set()

        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        time.sleep(0.03)
        assert not woke.is_set()
        assert runner.answer_now_session(sid) is True
        assert woke.wait(timeout=1.0)
        assert mailbox2.closed_for_stop is True
        t.join(timeout=1.0)

        # LOW-13: _release_session_resources clears _published_agent_message_events.
        session._published_agent_message_events.add(("asgn-1", "m1", "delivered"))
        runner._release_session_resources(session, set(), release_hub=False)
        assert session._published_agent_message_events == set()
    finally:
        runner._close_mailbox_run(mailbox, cancel=True)
        await runner.shutdown()
