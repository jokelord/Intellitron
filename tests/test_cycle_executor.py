"""
Tests for backend/cycle/executor.py
"""

import asyncio
import json
import pytest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from backend.cycle.executor import CycleExecutor
from backend.cycle.models import CycleStartRequest, CycleStepRequest, ScheduledMessageRequest
from backend.llm_service import Message
from backend.security.path_policy import PathPolicy


def parse_sse_events(raw_lines: list[str]) -> list[dict]:
    """解析 SSE 事件行列表为 dict 列表"""
    events = []
    for line in raw_lines:
        line = line.strip()
        if line.startswith("data: ") and line != "data: [DONE]":
            try:
                events.append(json.loads(line[6:]))
            except json.JSONDecodeError:
                pass
    return events


@pytest.fixture
def mock_agent_runner():
    runner = MagicMock()

    def fake_stage(session_id, *_args, **_kwargs):
        return SimpleNamespace(session_id=session_id, _accepted=False)

    async def fake_stream(
        session_id,
        message,
        mode,
        images=None,
        admission_stage=None,
        on_run_registered=None,
        **_kwargs,
    ):
        if on_run_registered is not None:
            on_run_registered(admission_stage, frozenset())
        if admission_stage is not None:
            admission_stage._accepted = True
        yield 'data: {"type": "content", "content": "test reply"}\n\n'
        yield 'data: {"type": "done"}\n\n'

    runner.stage_agent_request_admission.side_effect = fake_stage
    runner.run_stream = fake_stream
    return runner


@pytest.fixture
def mock_camera_service():
    service = MagicMock()
    service.capture.return_value = [
        {"camera_index": 0, "image_base64": "data:image/jpeg;base64,AAAA"}
    ]
    return service


@pytest.fixture
def executor(mock_agent_runner, mock_camera_service):
    return CycleExecutor(
        agent_runner=mock_agent_runner,
        camera_service=mock_camera_service,
        max_depth=5,
        max_duration=3_600,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("share_context", [True, False])
async def test_cycle_chat_sends_photos_and_uses_cycle_owned_history(mock_camera_service, share_context):
    prompts = []

    async def stream(messages, **kwargs):
        prompts.append((messages, kwargs))
        yield {"content": "picture answer"}

    executor = CycleExecutor(None, mock_camera_service, llm_service=SimpleNamespace(chat_stream_async=stream))
    steps = [CycleStepRequest(type="message", message="Describe it", photo=[0]),
             CycleStepRequest(type="message", message="Follow-up")]
    events = parse_sse_events([chunk async for chunk in executor.start("photos", steps, share_context=share_context)])
    image = mock_camera_service.capture.return_value[0]["image_base64"]
    first_turn = Message(role="user", content=[{"type": "text", "text": "Describe it"},
                                              {"type": "image_url", "image_url": {"url": image}}])
    assert prompts[0][0] == [first_turn]
    expected_history = [first_turn, Message(role="assistant", content="picture answer")] if share_context else []
    assert prompts[1][0] == [*expected_history, Message(role="user", content="Follow-up")]
    assert prompts[0][1]["request_id"] != prompts[1][1]["request_id"]
    assert [event["content"] for event in events if event["type"] == "llm_done"] == ["picture answer"] * 2
    assert executor.registry.resolve("photos").chat_history == []


@pytest.mark.anyio
async def test_cycle_chat_stop_closes_only_its_active_stream(mock_camera_service):
    started = asyncio.Event()
    closed = asyncio.Event()

    async def stream(messages, **kwargs):
        try:
            started.set()
            await asyncio.Event().wait()
            yield {"content": "unreachable"}
        finally:
            closed.set()

    executor = CycleExecutor(None, mock_camera_service, llm_service=SimpleNamespace(chat_stream_async=stream))
    record = executor.ensure_run(CycleStartRequest(cycle_run_id="stop-chat", steps=[
        CycleStepRequest(type="message", message="Describe it", photo=[0]),
    ]))
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert executor.stop("stop-chat")
        await asyncio.wait_for(record.producer_task, 1)
        assert closed.is_set()
        assert record.status == "stopped"
        assert record.chat_history == []
    finally:
        await executor.shutdown()


@pytest.mark.anyio
async def test_cycle_photo_only_failure_does_not_submit_a_blank_turn(mock_camera_service):
    mock_camera_service.capture.return_value = [{"camera_index": 0, "error": "cannot open camera"}]
    service = MagicMock()
    executor = CycleExecutor(None, mock_camera_service, llm_service=service)
    steps = [CycleStepRequest(type="message", photo=[0])]
    events = parse_sse_events([chunk async for chunk in executor.start("failed-photo", steps)])
    assert any(e["type"] == "photo_captured" and e["error"] == "cannot open camera" for e in events)
    assert any(e["type"] == "step_failed" for e in events)
    assert not any(e["type"] == "llm_done" for e in events)
    service.chat_stream_async.assert_not_called()


@pytest.mark.anyio
async def test_scheduled_cycle_chat_sends_camera_only_step(mock_camera_service):
    now = [datetime(2026, 9, 17, 12, tzinfo=UTC)]
    prompts = []

    async def stream(messages, **kwargs):
        prompts.append(messages)
        yield {"content": "scheduled photo answer"}

    executor = CycleExecutor(None, mock_camera_service, now=lambda: now[0],
                             llm_service=SimpleNamespace(chat_stream_async=stream))
    record = executor.ensure_run(CycleStartRequest(cycle_run_id="scheduled-photo", timezone="UTC", steps=[],
        scheduled_messages=[ScheduledMessageRequest(id="photo", time="12:00:01", recurrence="once", photo=[0])]))
    now[0] += timedelta(seconds=2)
    try:
        await asyncio.wait_for(record.producer_task, 1)
        events = [entry.payload for _, entry in record.hub.records]
        assert len(prompts) == 1
        assert prompts[0][0].content == [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}]
        assert any(e["type"] == "llm_done" and e["track"] == "scheduled" for e in events)
    finally:
        await executor.shutdown()


@pytest.mark.anyio
async def test_cycle_binds_camera_indices_once_before_ordinary_and_scheduled_steps(mock_camera_service):
    now = [datetime(2026, 9, 17, 12, tzinfo=UTC)]
    bindings = {0: object(), 1: object()}
    bind = MagicMock(return_value=bindings)

    async def stream(messages, **kwargs):
        assert bind.call_count == 1
        now[0] += timedelta(seconds=2)
        yield {"content": "photo answer"}

    executor = CycleExecutor(None, mock_camera_service, now=lambda: now[0],
                             llm_service=SimpleNamespace(chat_stream_async=stream), bind_camera_indices=bind)
    record = executor.ensure_run(CycleStartRequest(cycle_run_id="bound-cameras", timezone="UTC",
        steps=[CycleStepRequest(type="cycle", cycle_count=1, cycle_steps=[CycleStepRequest(type="message", photo=[0])])],
        scheduled_messages=[ScheduledMessageRequest(id="photo", time="12:00:01", recurrence="once", photo=[1])]))
    try:
        await asyncio.wait_for(record.producer_task, 1)
        bind.assert_called_once_with({0, 1})
        assert [call.args for call in mock_camera_service.capture.call_args_list] == [([0],), ([1],)]
        assert all(call.kwargs["bindings"] is bindings for call in mock_camera_service.capture.call_args_list)
    finally:
        await executor.shutdown()


@pytest.mark.parametrize("index", [True, -1, 1.5, "1"])
def test_cycle_rejects_invalid_camera_indices_on_both_tracks(index):
    with pytest.raises(ValueError, match="photo"):
        CycleStepRequest(type="message", message="Describe it", photo=[index])
    with pytest.raises(ValueError, match="photo"):
        ScheduledMessageRequest(id="photo", time="12:00:00", recurrence="once", photo=[index])


class TestWaitStep:
    """测试 wait 步骤"""

    @pytest.mark.anyio
    async def test_wait_step_emits_events(self, executor):
        steps = [CycleStepRequest(type="wait", wait=0.05)]
        events_raw = []
        async for chunk in executor.start("s1", steps, agent_mode=False):
            events_raw.append(chunk)
        events = parse_sse_events(events_raw)
        types = [e["type"] for e in events]
        assert "cycle_started" in types
        assert "step_begin" in types
        assert "step_end" in types
        assert "cycle_completed" in types

    @pytest.mark.anyio
    async def test_wait_step_path(self, executor):
        steps = [CycleStepRequest(type="wait", wait=0.01)]
        events_raw = []
        async for chunk in executor.start("s1", steps, agent_mode=False):
            events_raw.append(chunk)
        events = parse_sse_events(events_raw)
        begin = [e for e in events if e["type"] == "step_begin"][0]
        assert begin["path"] == [0]


class TestMessageStep:
    """测试 message 步骤"""

    @pytest.mark.anyio
    async def test_message_step_calls_llm(self, executor):
        steps = [CycleStepRequest(type="message", message="Hello")]
        events_raw = []
        async for chunk in executor.start("s1", steps, agent_mode=True):
            events_raw.append(chunk)
        events = parse_sse_events(events_raw)
        types = [e["type"] for e in events]
        assert "step_begin" in types
        assert "llm_done" in types

    @pytest.mark.anyio
    async def test_message_with_photo(self, executor, mock_camera_service):
        steps = [CycleStepRequest(type="message", message="Describe", photo=[0])]
        events_raw = []
        async for chunk in executor.start("s1", steps, agent_mode=True):
            events_raw.append(chunk)
        events = parse_sse_events(events_raw)
        types = [e["type"] for e in events]
        assert "photo_captured" in types
        mock_camera_service.capture.assert_called_once_with([0])

    @pytest.mark.anyio
    async def test_llm_done_content(self, executor):
        steps = [CycleStepRequest(type="message", message="Hello")]
        events_raw = []
        async for chunk in executor.start("s1", steps, agent_mode=True):
            events_raw.append(chunk)
        events = parse_sse_events(events_raw)
        done_events = [e for e in events if e["type"] == "llm_done"]
        assert len(done_events) == 1
        assert done_events[0]["content"] == "test reply"

    @pytest.mark.anyio
    async def test_share_context_reuses_same_session_across_rounds(self, executor):
        calls = []

        async def fake_stream(session_id, message, mode, **kwargs):
            calls.append(session_id)
            stage = kwargs["admission_stage"]
            kwargs["on_run_registered"](stage, frozenset())
            stage._accepted = True
            yield 'data: {"type": "content", "content": "ok"}\n\n'
            yield 'data: {"type": "done"}\n\n'

        executor._agent_runner.run_stream = fake_stream

        steps = [
            CycleStepRequest(type="message", message="Round 1"),
            CycleStepRequest(type="message", message="Round 2"),
        ]

        events_raw = []
        async for chunk in executor.start(
            "cycle-shared", steps, agent_mode=True, share_context=True
        ):
            events_raw.append(chunk)

        assert len(calls) == 2
        assert calls[0] == calls[1]
        assert calls[0] != "cycle-shared"
        assert PathPolicy.is_canonical_session_id(calls[0])

    @pytest.mark.anyio
    async def test_without_share_context_uses_distinct_cycle_private_sessions(
        self, executor
    ):
        calls = []

        async def fake_stream(session_id, message, mode, **kwargs):
            calls.append(session_id)
            stage = kwargs["admission_stage"]
            kwargs["on_run_registered"](stage, frozenset())
            stage._accepted = True
            yield 'data: {"type": "session_start", "session_id": "generated-a"}\n\n'
            yield 'data: {"type": "content", "content": "ok"}\n\n'
            yield 'data: {"type": "done"}\n\n'

        executor._agent_runner.run_stream = fake_stream

        steps = [
            CycleStepRequest(type="message", message="Round 1"),
            CycleStepRequest(type="message", message="Round 2"),
        ]

        async for _ in executor.start(
            "cycle-fresh", steps, agent_mode=True, share_context=False
        ):
            pass

        assert len(calls) == 2
        assert calls[0] != calls[1]
        assert all(PathPolicy.is_canonical_session_id(value) for value in calls)

    @pytest.mark.anyio
    async def test_pre_accept_failure_rolls_back_cycle_admission(self):
        """Removing Cycle's rollback finally must leave the fake pending set dirty."""

        class PendingRunner:
            def __init__(self):
                self.pending: set[str] = set()
                self.rolled_back: list[str] = []

            def stage_agent_request_admission(self, session_id, *_args, **_kwargs):
                if session_id in self.pending:
                    raise RuntimeError("session remains pending")
                self.pending.add(session_id)
                return SimpleNamespace(session_id=session_id, _accepted=False)

            async def run_stream(self, *_args, **_kwargs):
                raise RuntimeError("pre-accept startup failed")
                yield  # pragma: no cover

            def rollback_agent_request_stage(self, stage):
                self.pending.discard(stage.session_id)
                self.rolled_back.append(stage.session_id)

        runner = PendingRunner()
        executor = CycleExecutor(runner, MagicMock())
        events = [
            value
            async for value in executor.start(
                str(uuid4()),
                [CycleStepRequest(type="message", message="hello")],
                agent_mode=True,
                share_context=True,
            )
        ]

        assert runner.pending == set()
        assert len(runner.rolled_back) == 1
        assert any('"type": "step_failed"' in event for event in events)
        assert any('"type": "cycle_completed"' in event for event in events)

    @pytest.mark.anyio
    async def test_subscriber_cancellation_retains_admission_until_explicit_stop(self):
        """Detaching does not cancel work; Stop releases the exact admission."""

        entered = asyncio.Event()

        class PendingRunner:
            def __init__(self):
                self.pending: set[str] = set()

            def stage_agent_request_admission(self, session_id, *_args, **_kwargs):
                self.pending.add(session_id)
                return SimpleNamespace(session_id=session_id, _accepted=False)

            async def run_stream(self, *_args, **_kwargs):
                entered.set()
                await asyncio.Event().wait()
                yield  # pragma: no cover

            def rollback_agent_request_stage(self, stage):
                self.pending.discard(stage.session_id)

        runner = PendingRunner()
        executor = CycleExecutor(runner, MagicMock())
        run_id = str(uuid4())

        async def consume():
            async for _ in executor.start(
                run_id,
                [CycleStepRequest(type="message", message="hello")],
                agent_mode=True,
                share_context=True,
            ):
                pass

        task = asyncio.create_task(consume())
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(runner.pending) == 1
        executor.stop(run_id)
        await asyncio.wait_for(executor.registry.resolve(run_id).producer_task, 1)
        assert runner.pending == set()


class TestCycleStep:
    """测试嵌套 cycle 步骤"""

    @pytest.mark.anyio
    async def test_cycle_repeats(self, executor):
        steps = [
            CycleStepRequest(
                type="cycle",
                cycle_count=2,
                cycle_steps=[CycleStepRequest(type="wait", wait=0.01)],
            )
        ]
        events_raw = []
        async for chunk in executor.start("s1", steps, agent_mode=False):
            events_raw.append(chunk)
        events = parse_sse_events(events_raw)
        step_begins = [e for e in events if e["type"] == "step_begin"]
        # 1 cycle step_begin + 2 x wait step_begin = 3
        assert len(step_begins) == 3

    @pytest.mark.anyio
    async def test_multiple_steps_in_sequence(self, executor):
        steps = [
            CycleStepRequest(type="wait", wait=0.01),
            CycleStepRequest(type="wait", wait=0.01),
            CycleStepRequest(type="wait", wait=0.01),
        ]
        events_raw = []
        async for chunk in executor.start("s1", steps, agent_mode=False):
            events_raw.append(chunk)
        events = parse_sse_events(events_raw)
        step_begins = [e for e in events if e["type"] == "step_begin"]
        assert len(step_begins) == 3
        # Check paths
        assert step_begins[0]["path"] == [0]
        assert step_begins[1]["path"] == [1]
        assert step_begins[2]["path"] == [2]


class TestStop:
    """测试停止功能"""

    @pytest.mark.anyio
    async def test_stop_cancels_execution(self, executor):
        steps = [
            CycleStepRequest(type="wait", wait=10),
            CycleStepRequest(type="wait", wait=10),
        ]

        events_raw = []

        async def collect():
            async for chunk in executor.start("s1", steps, agent_mode=False):
                events_raw.append(chunk)

        task = asyncio.create_task(collect())
        await asyncio.sleep(0.1)
        executor.stop("s1")
        await task

        events = parse_sse_events(events_raw)
        types = [e["type"] for e in events]
        assert "cycle_stopped" in types
        assert "cycle_completed" not in types

    def test_stop_uses_targeted_request_abort_when_agent_request_is_active(self):
        agent_runner = MagicMock()
        agent_runner.get_current_request_id.return_value = "req-cycle-123"
        executor = CycleExecutor(
            agent_runner=agent_runner,
            camera_service=MagicMock(),
            max_depth=5,
            max_duration=3_600,
        )
        executor._cancel_events["cycle-session"] = asyncio.Event()
        executor._agent_session_ids["cycle-session"] = "agent-session"

        with (
            patch("backend.config.get_config") as mock_get_config,
            patch("backend.llm_service.abort_request_by_id") as mock_abort_request_by_id,
            patch("backend.llm_service.abort_sglang_all") as mock_abort_all,
        ):
            mock_get_config.return_value = MagicMock(
                sglang=MagicMock(host="127.0.0.1", port=30000)
            )

            stopped = executor.stop("cycle-session")

        assert stopped is True
        agent_runner.abort_session.assert_called_once_with("agent-session")
        agent_runner.get_current_request_id.assert_called_once_with("agent-session")
        mock_abort_request_by_id.assert_called_once_with(
            "req-cycle-123",
            "http://127.0.0.1:30000",
            fallback_to_abort_all=False,
        )
        mock_abort_all.assert_not_called()


class TestDepthLimit:
    """测试嵌套深度限制"""

    @pytest.mark.anyio
    async def test_exceeds_max_depth(self):
        executor = CycleExecutor(
            agent_runner=MagicMock(),
            camera_service=MagicMock(),
            max_depth=1,
            max_duration=3_600,
        )
        steps = [
            CycleStepRequest(
                type="cycle",
                cycle_count=1,
                cycle_steps=[
                    CycleStepRequest(
                        type="cycle",
                        cycle_count=1,
                        cycle_steps=[CycleStepRequest(type="wait", wait=0.01)],
                    )
                ],
            )
        ]
        events_raw = []
        async for chunk in executor.start("s1", steps, agent_mode=False):
            events_raw.append(chunk)
        events = parse_sse_events(events_raw)
        types = [e["type"] for e in events]
        assert "cycle_error" in types


class TestDoneTerminator:
    """测试 SSE 终止符"""

    @pytest.mark.anyio
    async def test_ends_with_done(self, executor):
        steps = [CycleStepRequest(type="wait", wait=0.01)]
        events_raw = []
        async for chunk in executor.start("s1", steps, agent_mode=False):
            events_raw.append(chunk)
        assert any("data: [DONE]" in line for line in events_raw)


@pytest.mark.anyio
async def test_cycle_stop_settles_children_before_cleanup(tmp_path):
    """Plan T8: CycleExecutor.stop while manager waits settles gated children before cleanup finishes."""
    import threading
    from copy import deepcopy
    from backend.agent.agent_runner import AgentRunner
    from backend.config import get_config
    from backend.llm_service import GenerationResult
    from backend.session_hub_runtime import SessionHubRuntime

    cfg = deepcopy(get_config())
    cfg.model.model_type = "text"
    cfg.inference.tool_protocol = "qwen35-native"
    cfg.agent.entry_agent_name = "manager_agent"
    cfg.agent.enabled_agent_profiles = ["manager_agent", "basic_agent"]
    cfg.agent.manager_agent_max_parallel_children = 2
    cfg.agent.session_temp_base_dir = str(tmp_path / "sessions")
    cfg.compact.enabled = False

    child_entered = threading.Event()
    child_settled_at_cleanup_check = {"settled": False}
    manager_waiting = threading.Event()
    manager_calls = {"count": 0}

    service = MagicMock(config=cfg, active_backend="sglang")
    service.get_stream_usage.return_value = {}

    def fake_chat(**kwargs):
        manager_calls["count"] += 1
        if manager_calls["count"] == 1:
            text = (
                "<tool_call>\n<function=dispatching_parallel_agent>\n"
                "<parameter=child_id>\ngated-cycle-child\n</parameter>\n"
                "<parameter=task>\nInspect gated source carefully and report findings.\n</parameter>\n"
                "</function>\n</tool_call>"
            )
        else:
            manager_waiting.set()
            text = "Waiting for child worker."
        return iter([{"content": text}]) if kwargs.get("stream") else GenerationResult(text=text)

    service.chat.side_effect = fake_chat
    runner = AgentRunner(service, cfg, session_hub_runtime=SessionHubRuntime())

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
    real_wait_cleanup = runner.wait_for_agent_request_run_cleanup

    async def tracked_wait_cleanup(stage, scope_ids):
        await real_wait_cleanup(stage, scope_ids)
        with runner._child_agent_lock:
            workers_alive = any(
                w.thread is not None and w.thread.is_alive()
                for bucket in runner._mailbox_workers.values()
                for w in bucket.values()
            )
            all_children_settled = all(
                run.settlement_done_event.is_set()
                for run in runner.child_agent_runs.values()
            )
        child_settled_at_cleanup_check["settled"] = (not workers_alive) and all_children_settled

    runner.wait_for_agent_request_run_cleanup = tracked_wait_cleanup  # type: ignore[method-assign]

    executor = CycleExecutor(
        agent_runner=runner,
        camera_service=None,
        max_depth=5,
        max_duration=60,
    )
    try:
        record = executor.ensure_run(
            CycleStartRequest(
                cycle_run_id="cycle-stop-mailbox",
                steps=[CycleStepRequest(type="message", message="Delegate one gated task.")],
                agent_mode=True,
                show_agent_steps=True,
            )
        )
        assert await asyncio.to_thread(child_entered.wait, 5.0)
        assert await asyncio.to_thread(manager_waiting.wait, 5.0)
        await asyncio.sleep(0.05)

        assert executor.stop("cycle-stop-mailbox") is True
        await asyncio.wait_for(record.producer_task, 5.0)

        assert child_settled_at_cleanup_check["settled"] is True
        assert record.status == "stopped"
        events = [entry.payload for _, entry in record.hub.records]
        llm_done_text = "".join(
            str(e.get("content") or "") for e in events if e.get("type") == "llm_done"
        )
        assert "agent_mailbox_message" not in llm_done_text
        for session_id in runner.sessions.session_ids():
            sess = runner.sessions.get(session_id)
            if sess is not None:
                assert sess.capture_active_run_scopes() == frozenset()
    finally:
        await executor.shutdown()
        await runner.shutdown()
