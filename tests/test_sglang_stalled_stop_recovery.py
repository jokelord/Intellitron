"""Regression tests for stopping an Agent run when SGLang stalls after streaming."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
import uuid
from unittest.mock import patch

from fastapi import FastAPI
import httpx
import pytest
from smolagents.memory import ActionStep, Timing
from smolagents.tools import Tool

from backend.agent.agent_runner import (
    AgentRunner,
    AgentSession,
    current_session_context,
    session_request_manager,
)
from backend.api.agent import router as agent_router
from backend.config import get_config
from backend.llm_service import (
    LLMService,
    SGLangProvider,
    active_upstream_request_ids,
)
from backend.request_lifecycle import RequestLifecycleRegistry
from backend.session_hub_runtime import SessionHubRuntime


class _CountingTool(Tool):
    name = "sample_tool"
    description = "Test tool that records invocations."
    inputs = {"query": {"type": "string", "description": "query"}}
    output_type = "string"

    def __init__(self):
        super().__init__()
        self.calls: list[str] = []

    def forward(self, query: str) -> str:
        self.calls.append(query)
        return f"ran:{query}"


def _build_sglang_config(port: int, *, tool_protocol: str = "qwen35-native"):
    cfg = deepcopy(get_config())
    cfg.sglang.host = "127.0.0.1"
    cfg.sglang.port = port
    cfg.inference.timeout = 30
    cfg.inference.tool_protocol = tool_protocol
    cfg.inference.stream = True
    cfg.agent.entry_agent_name = "basic_agent"
    cfg.agent.max_steps = 4
    return cfg


async def _start_asgi_streaming_post(app: FastAPI, path: str, payload: dict):
    """Invoke an ASGI SSE route concurrently without buffering the whole response."""
    body_bytes = json.dumps(payload).encode("utf-8")
    body_sent = False
    disconnect_event = asyncio.Event()
    chunks_queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    status_future: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        await disconnect_event.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            if not status_future.done():
                status_future.set_result(message["status"])
        elif message["type"] == "http.response.body":
            chunk = message.get("body", b"")
            if chunk:
                await chunks_queue.put(chunk)
            if not message.get("more_body", False):
                await chunks_queue.put(None)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body_bytes)).encode("ascii")),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8090),
    }
    task = asyncio.create_task(app(scope, receive, send))
    status = await asyncio.wait_for(status_future, timeout=5.0)
    return status, chunks_queue, disconnect_event, task


def test_agent_stop_on_hung_sglang_releases_active_run_for_next_message():
    """End-to-end reproduction of the 409 'already has an active run' bug:

    1. Turn 1 streams partial text from SGLang, then SGLang's scheduler hangs
       (keeps /v1/chat/completions open without sending more bytes).
    2. User clicks Stop -> POST /v1/agent/stop -> SGLang HTTP frontend replies
       200 OK to /abort_request without closing the hung stream.
    3. Backend must still wake the blocked SGLang stream reader via socket
       shutdown, unwind the Agent worker, release its run scope, and allow
       Turn 2 on the same session_id without HTTP 409.
    """
    turn_counter = [0]
    first_chunk_sent = threading.Event()
    turn1_disconnected = threading.Event()
    release_hung_server = threading.Event()
    abort_rids: list[str | None] = []

    class HungThenHealthySGLangHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/abort_request":
                abort_rids.append(body.get("rid"))
                payload = b'{"status":"ok"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()
                return

            if self.path == "/v1/chat/completions":
                turn_counter[0] += 1
                current_turn = turn_counter[0]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                if current_turn == 1:
                    chunk1 = (
                        b'data: {"choices":[{"delta":{"content":"Let me run the search.\\n\\n"}}]}\n\n'
                    )
                    chunk2 = (
                        b'data: {"choices":[{"delta":{"content":"OK, executing now.\\n\\n"}}]}\n\n'
                    )
                    self.wfile.write(f"{len(chunk1):x}\r\n".encode("ascii") + chunk1 + b"\r\n")
                    self.wfile.write(f"{len(chunk2):x}\r\n".encode("ascii") + chunk2 + b"\r\n")
                    self.wfile.flush()
                    first_chunk_sent.set()
                    # Hung SGLang scheduler: keep socket open despite /abort_request 200 OK.
                    self.connection.settimeout(0.2)
                    deadline = time.monotonic() + 8.0
                    while time.monotonic() < deadline and not release_hung_server.is_set():
                        try:
                            data = self.connection.recv(1)
                            if data == b"":
                                turn1_disconnected.set()
                                break
                        except TimeoutError:
                            continue
                        except OSError:
                            turn1_disconnected.set()
                            break
                    self.close_connection = True
                    return

                # Turn 2: healthy response completes immediately.
                chunk = b'data: {"choices":[{"delta":{"content":"Recovered cleanly."}}]}\n\n'
                done = b"data: [DONE]\n\n"
                self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                self.wfile.write(f"{len(done):x}\r\n".encode("ascii") + done + b"\r\n")
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                self.close_connection = True
                return

            self.send_response(404)
            self.end_headers()

        def log_message(self, *_args):
            pass

    async def _run_scenario(port: int):
        cfg = _build_sglang_config(port)
        service = LLMService(config=cfg)
        provider = SGLangProvider(cfg)
        provider._api_url = f"http://127.0.0.1:{port}/v1"
        provider._loaded = True
        service._provider = provider
        service._active_backend = "sglang"

        runtime = SessionHubRuntime()
        registry = RequestLifecycleRegistry()
        runner = AgentRunner(service, cfg, session_hub_runtime=runtime)

        app = FastAPI()
        app.include_router(agent_router)
        app.state.agent_runner = runner
        app.state.request_lifecycle_registry = registry
        app.state.session_hub_runtime = runtime

        session_id = str(uuid.uuid4())
        turn1_request_id = f"req-turn1-{uuid.uuid4().hex}"
        turn2_request_id = f"req-turn2-{uuid.uuid4().hex}"

        transport = httpx.ASGITransport(app=app)
        with patch("backend.api.agent.get_config", return_value=cfg), patch(
            "backend.config.get_config", return_value=cfg
        ):
            status, chunks_queue, disconnect_event, turn1_task = (
                await _start_asgi_streaming_post(
                    app,
                    "/v1/agent/chat",
                    {
                        "session_id": session_id,
                        "request_id": turn1_request_id,
                        "message": "Search the Lua files",
                        "stream": True,
                    },
                )
            )
            assert status == 200

            # Wait until Turn 1 has actually streamed the first chunk from SGLang and stalled.
            received_text = ""
            while "Let me run the search." not in received_text:
                chunk = await asyncio.wait_for(chunks_queue.get(), timeout=5.0)
                assert chunk is not None
                received_text += chunk.decode("utf-8", errors="ignore")

            assert first_chunk_sent.is_set()

            # Detach SSE and click Stop (exact frontend Stop sequence).
            disconnect_event.set()
            try:
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver"
                ) as client:
                    stop_resp = await client.post(
                        "/v1/agent/stop",
                        json={
                            "session_id": session_id,
                            "expected_request_id": turn1_request_id,
                        },
                    )
                    assert stop_resp.status_code == 200
                    assert stop_resp.json() == {
                        "status": "stopped",
                        "session_id": session_id,
                    }

                    # Upstream socket must disconnect promptly and worker must release active run.
                    assert await asyncio.to_thread(turn1_disconnected.wait, 2.0), (
                        "Hung SGLang TCP stream was not interrupted after /v1/agent/stop"
                    )
                    session = runner.sessions.get(session_id)
                    assert session is not None

                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        if (
                            not session.run_in_progress
                            and not session.capture_active_run_scopes()
                            and runner.get_current_request_id(session_id) is None
                            and not session.event_hub.has_active_producer
                        ):
                            break
                        await asyncio.sleep(0.02)

                    assert session.run_in_progress is False
                    assert session.capture_active_run_scopes() == frozenset()
                    assert runner.get_current_request_id(session_id) is None
                    assert session.event_hub.has_active_producer is False

                    # Turn 2 on the same session must succeed (HTTP 200), NOT fail with HTTP 409.
                    turn2_resp = await client.post(
                        "/v1/agent/chat",
                        json={
                            "session_id": session_id,
                            "request_id": turn2_request_id,
                            "message": "Continue without repeating",
                            "stream": True,
                        },
                    )
                    assert turn2_resp.status_code == 200
                    assert "Recovered cleanly." in turn2_resp.text
                    assert abort_rids and all(rid for rid in abort_rids)
                    assert active_upstream_request_ids() == ()
            finally:
                release_hung_server.set()
                await asyncio.wait_for(turn1_task, timeout=5.0)

    with ThreadingHTTPServer(("127.0.0.1", 0), HungThenHealthySGLangHandler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(_run_scenario(server.server_port))
        finally:
            release_hung_server.set()
            server.shutdown()
            thread.join()


def test_step_stream_does_not_execute_tools_after_stream_abort():
    """If a stream already emitted a complete tool call before Stop interrupted it,
    _step_stream must not launch process_tool_calls after abort."""
    cfg = deepcopy(get_config())
    cfg.inference.tool_protocol = "legacy_text"
    service = LLMService(config=cfg, use_mock=True)
    runner = AgentRunner(service, cfg)
    agent = runner._build_profile_agent("basic_agent")
    tool = _CountingTool()
    agent.tools = {tool.name: tool}
    agent.managed_agents = {}

    def fake_chat(**kwargs):
        def _chunks():
            yield {
                "content": (
                    '<<TOOL_CALL>>\n'
                    '{\n'
                    '  "name": "sample_tool",\n'
                    '  "arguments": {"query": "lua"}\n'
                    '}\n'
                    '<<END_TOOL_CALL>>\n'
                ),
                "reasoning": None,
            }
            yield {"content": None, "reasoning": None, "aborted": True}

        return _chunks()

    agent.model.llm_service.chat = fake_chat
    session_id = str(uuid.uuid4())
    session = AgentSession(
        session_id=session_id,
        agent=agent,
        tool_protocol="legacy_text",
        mode="tool_calling",
    )
    agent._agent_session = session
    agent.model._session = session

    memory_step = ActionStep(step_number=1, timing=Timing(start_time=0.0, end_time=0.1))
    current_session_context.set(session_id, "scope-1")
    try:
        with patch.object(agent, "write_memory_to_messages", return_value=[]):
            outputs = list(agent._step_stream(memory_step))
    finally:
        current_session_context.clear()

    assert tool.calls == [], "Tool must not execute after upstream stream was aborted"
    assert getattr(agent, "interrupt_switch", False) is True
    assert getattr(memory_step, "_interrupted_by_stop", False) is True
    assert not any(getattr(o, "is_final_answer", False) for o in outputs)


def test_step_stream_does_not_raise_parsing_error_on_truncated_aborted_tool_call():
    """Stopping mid-tool-call must not raise AgentParsingError into canonical memory."""
    cfg = deepcopy(get_config())
    cfg.inference.tool_protocol = "legacy_text"
    service = LLMService(config=cfg, use_mock=True)
    runner = AgentRunner(service, cfg)
    agent = runner._build_profile_agent("basic_agent")
    agent.tools = {}
    agent.managed_agents = {}

    def fake_chat(**kwargs):
        def _chunks():
            yield {"content": '<<TOOL_CALL>>\n{"name": "sample_tool"', "reasoning": None}
            yield {"content": None, "reasoning": None, "aborted": True}

        return _chunks()

    agent.model.llm_service.chat = fake_chat
    session_id = str(uuid.uuid4())
    session = AgentSession(
        session_id=session_id,
        agent=agent,
        tool_protocol="legacy_text",
        mode="tool_calling",
    )
    agent._agent_session = session
    agent.model._session = session

    memory_step = ActionStep(step_number=1, timing=Timing(start_time=0.0, end_time=0.1))
    current_session_context.set(session_id, "scope-2")
    try:
        with patch.object(agent, "write_memory_to_messages", return_value=[]):
            outputs = list(agent._step_stream(memory_step))
    finally:
        current_session_context.clear()

    assert getattr(agent, "interrupt_switch", False) is True
    assert getattr(memory_step, "_interrupted_by_stop", False) is True
    assert memory_step.error is None
    assert not any(getattr(o, "is_final_answer", False) for o in outputs)


@pytest.mark.asyncio
async def test_run_basic_stream_handles_provider_abort_even_before_abort_session():
    """If socket shutdown wakes _run_agent before abort_session() marks session.aborted,
    the turn must still terminate as aborted (not completed/error) and release its run scope."""
    cfg = deepcopy(get_config())
    cfg.inference.tool_protocol = "qwen35-native"
    service = LLMService(config=cfg, use_mock=True)
    runner = AgentRunner(service, cfg)
    agent = runner._build_profile_agent("basic_agent")
    agent.tools = {}
    agent.managed_agents = {}

    def fake_chat(**kwargs):
        def _chunks():
            yield {"content": "Let me run the search.", "reasoning": None}
            yield {"content": None, "reasoning": None, "aborted": True}

        return _chunks()

    agent.model.llm_service.chat = fake_chat
    session_id = str(uuid.uuid4())
    session = AgentSession(
        session_id=session_id,
        agent=agent,
        tool_protocol="qwen35-native",
        mode="tool_calling",
    )
    agent._agent_session = session
    agent.model._session = session
    runner.sessions.put(session)

    raw_events = []
    async for raw in runner._run_basic_stream(session, "Search Lua files", None):
        if raw.startswith("data: "):
            raw_events.append(json.loads(raw[6:]))

    event_types = [ev.get("type") for ev in raw_events]
    assert "aborted" in event_types
    assert "error" not in event_types
    assert "content" not in event_types
    assert session.run_in_progress is False
    assert session.capture_active_run_scopes() == frozenset()
    assert session_request_manager.get(session_id) is None
    action_steps = [s for s in agent.memory.steps if isinstance(s, ActionStep)]
    assert len(action_steps) == 1
    assert getattr(action_steps[0], "_interrupted_by_stop", False) is True
    assert action_steps[0].is_final_answer is False


@pytest.mark.asyncio
async def test_run_basic_stream_does_not_run_max_steps_fallback_after_last_step_abort():
    """Aborting on the final allowed step (step_number == max_steps) must not trigger
    smolagents' _handle_max_steps_reached / provide_final_answer fallback LLM call."""
    cfg = deepcopy(get_config())
    cfg.inference.tool_protocol = "qwen35-native"
    service = LLMService(config=cfg, use_mock=True)
    runner = AgentRunner(service, cfg)
    agent = runner._build_profile_agent("basic_agent")
    agent.max_steps = 1
    agent.tools = {}
    agent.managed_agents = {}

    chat_calls = []

    def fake_chat(**kwargs):
        chat_calls.append(kwargs)
        if len(chat_calls) == 1:
            def _chunks():
                yield {"content": "Partial last-step output", "reasoning": None}
                yield {"content": None, "reasoning": None, "aborted": True}

            return _chunks()
        raise AssertionError("Fallback provide_final_answer inference must not run after abort")

    agent.model.llm_service.chat = fake_chat
    session_id = str(uuid.uuid4())
    session = AgentSession(
        session_id=session_id,
        agent=agent,
        tool_protocol="qwen35-native",
        mode="tool_calling",
    )
    agent._agent_session = session
    agent.model._session = session
    runner.sessions.put(session)

    raw_events = []
    async for raw in runner._run_basic_stream(session, "Run one step", None):
        if raw.startswith("data: "):
            raw_events.append(json.loads(raw[6:]))

    assert len(chat_calls) == 1
    event_types = [ev.get("type") for ev in raw_events]
    assert "aborted" in event_types
    assert "error" not in event_types
    assert "content" not in event_types
    assert session.run_in_progress is False
    assert session.capture_active_run_scopes() == frozenset()


@pytest.mark.asyncio
async def test_run_basic_stream_still_rolls_back_and_settles_abort_if_flush_raises():
    """If an event flush helper fails in _run_agent's finally block during an abort,
    session.rollback_run_state() and run-scope cleanup must still execute."""
    cfg = deepcopy(get_config())
    cfg.inference.tool_protocol = "qwen35-native"
    service = LLMService(config=cfg, use_mock=True)
    runner = AgentRunner(service, cfg)
    agent = runner._build_profile_agent("basic_agent")
    agent.tools = {}
    agent.managed_agents = {}

    def fake_chat(**kwargs):
        def _chunks():
            yield {"content": "Partial output before stop", "reasoning": None}
            yield {"content": " second chunk", "reasoning": None}
            session.abort()
            yield {"content": None, "reasoning": None, "aborted": True}

        return _chunks()

    agent.model.llm_service.chat = fake_chat
    session_id = str(uuid.uuid4())
    session = AgentSession(
        session_id=session_id,
        agent=agent,
        tool_protocol="qwen35-native",
        mode="tool_calling",
        current_agent_name="coordinator_2",
    )
    agent._agent_session = session
    agent.model._session = session
    agent.state["marker"] = "baseline"
    runner.sessions.put(session)

    rollback_calls = []
    original_rollback = session.rollback_run_state

    def spy_rollback(*args, **kwargs):
        rollback_calls.append((args, kwargs))
        return original_rollback(*args, **kwargs)

    session.rollback_run_state = spy_rollback

    def broken_timeline_event(*args, **kwargs):
        if kwargs.get("kind") == "message_completed":
            raise RuntimeError("simulated timeline flush failure")
        return original_queue_timeline(*args, **kwargs)

    original_queue_timeline = runner._queue_timeline_message_event
    runner._queue_timeline_message_event = broken_timeline_event

    raw_events = []
    async for raw in runner._run_basic_stream(
        session, "Trigger abort flush failure", None
    ):
        if raw.startswith("data: "):
            raw_events.append(json.loads(raw[6:]))

    # Wait briefly for worker thread cleanup after SSE generator exits on abort.
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and (
        session.run_in_progress or not rollback_calls
    ):
        await asyncio.sleep(0.02)

    assert len(rollback_calls) == 1, "rollback_run_state must run even when event flush fails"
    assert session.check_aborted() is False, "rollback_run_state must clear abort flag"
    assert session.run_in_progress is False
    assert session.capture_active_run_scopes() == frozenset()
