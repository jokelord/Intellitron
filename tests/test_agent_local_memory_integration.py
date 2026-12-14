"""Local memory belongs to one admitted top-level user turn, never UI history."""
import asyncio
import json
import sys
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from smolagents.memory import TaskStep
from smolagents.utils import AgentGenerationError

from backend.agent.agent_runner import AgentRunner
from backend.api.agent import AgentChatRequest, router
from backend.config import get_config
from backend.cycle.executor import CycleExecutor
from backend.cycle.models import CycleStartRequest, CycleStepRequest
from backend.llm_service import GenerationResult
from backend.request_lifecycle import RequestLifecycleRegistry
from backend.session_hub_runtime import SessionHubRuntime
from backend.retrieval.contracts import MemorySource


RAW = "Use our deployment format."
MEMORY_TEXT = "version, flags, checks"
ENRICHED = RAW + '\n\n[local reference]\n{"text":"version, flags, checks"}'


class MemoryService:
    def __init__(self):
        self.calls = []

    async def prepare_user_turn(self, raw, *, enabled, **kwargs):
        self.calls.append((raw, enabled, kwargs))
        return SimpleNamespace(raw_user_text=raw, model_user_content=ENRICHED if enabled else raw,
            status="matched" if enabled else "disabled",
            sources=(MemorySource("preferences.md", 3, 5),) if enabled else (),
            memory_texts=(MEMORY_TEXT,) if enabled else ())


def make_runner(profile="basic_agent", protocol="legacy_text"):
    cfg = deepcopy(get_config())
    cfg.model.model_type = "text"
    cfg.agent.entry_agent_name = profile
    cfg.agent.enabled_agent_profiles = ["coordinator_1", "coordinator_2", "basic_agent", "manager_agent"]
    cfg.inference.tool_protocol = protocol
    cfg.compact.enabled = False
    service = MagicMock(config=cfg, active_backend="sglang")
    service.get_stream_usage.return_value = {}

    def chat(**kwargs):
        if kwargs.get("stream"):
            return iter([{"content": "Saved answer."}])
        return GenerationResult(text="Saved answer.")

    service.chat.side_effect = chat
    runner = AgentRunner(service, cfg, session_hub_runtime=SessionHubRuntime())
    runner.local_memory_service = MemoryService()
    return runner, service


def app_for(runner, registry):
    app = FastAPI()
    app.include_router(router)
    from backend.api.session_hub import router as hub_router
    app.include_router(hub_router)
    app.state.agent_runner = runner
    app.state.request_lifecycle_registry = registry
    app.state.session_hub_runtime = runner.session_hub_runtime
    return app


@pytest.mark.parametrize("value", ["true", "false", 0, 1, None, [], {}])
@pytest.mark.parametrize("model,payload", [(AgentChatRequest, {"message": RAW}),
                                         (CycleStartRequest, {"steps": []})])
def test_wire_flag_rejects_non_boolean_values(model, payload, value):
    with pytest.raises(ValidationError):
        model(**payload, enable_local_memory=value)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("registry_enabled", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
def test_public_api_forwards_frozen_flag_and_keeps_user_display_raw(stream, registry_enabled, enabled):
    runner, service = make_runner()
    registry = RequestLifecycleRegistry() if registry_enabled else None
    with TestClient(app_for(runner, registry)) as client:
        response = client.post("/v1/agent/chat", json={"session_id": "123e4567-e89b-12d3-a456-426614174110", "message": RAW,
            "stream": stream, "enable_local_memory": enabled})
    assert response.status_code == 200, response.text
    assert runner.local_memory_service.calls[0][:2] == (RAW, enabled)
    assert len(runner.local_memory_service.calls) == 1
    session = runner.sessions.get("123e4567-e89b-12d3-a456-426614174110")
    tasks = [s.task for s in session.agent.memory.steps if isinstance(s, TaskStep)]
    assert tasks == [ENRICHED if enabled else RAW]
    if registry_enabled and stream:
        assert ENRICHED not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("profile", ["basic_agent", "manager_agent", "coordinator_1"])
@pytest.mark.parametrize("protocol", ["legacy_text", "qwen35-native"])
async def test_runner_retains_exact_prepared_tail_for_profiles_and_next_turn(stream, profile, protocol):
    runner, _ = make_runner(profile, protocol)
    if stream:
        _ = [e async for e in runner.run_stream("123e4567-e89b-12d3-a456-426614174113", RAW, enable_local_memory=True)]
    else:
        await runner.run_sync("123e4567-e89b-12d3-a456-426614174113", RAW, enable_local_memory=True)
    session = runner.sessions.get("123e4567-e89b-12d3-a456-426614174113")
    tasks = [s.task for s in session.agent.memory.steps if isinstance(s, TaskStep)]
    assert len(tasks) == 1
    assert ENRICHED in tasks[0]
    if profile != "coordinator_1" or protocol == "legacy_text":
        assert tasks[0] == ENRICHED
    frozen = tasks[0]
    # Public producer admission awaits the coordinator's owned worker cleanup
    # before admitting the next turn; direct runner callers do the same here.
    await asyncio.wait_for(asyncio.to_thread(session.wait_for_run_scopes,
        session.capture_active_run_scopes()), 2)
    await runner.run_sync("123e4567-e89b-12d3-a456-426614174113", "Next ordinary turn.")
    assert [s.task for s in session.agent.memory.steps if isinstance(s, TaskStep)][0] == frozen
    assert len(runner.local_memory_service.calls) == 2
    assert runner.local_memory_service.calls[-1][1] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_stop_during_lookup_never_calls_model_or_appends_late_task(stream):
    runner, service = make_runner()
    sid = str(uuid4())
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked(*args, **kwargs):
        started.set()
        await release.wait()
        return SimpleNamespace(model_user_content=ENRICHED, status="matched", memory_texts=(MEMORY_TEXT,))

    runner.local_memory_service.prepare_user_turn = blocked
    async def run():
        if stream:
            return [e async for e in runner.run_stream(sid, RAW, enable_local_memory=True)]
        return await runner.run_sync(sid, RAW, enable_local_memory=True)
    task = asyncio.create_task(run())
    await asyncio.wait_for(started.wait(), 2)
    session = runner.sessions.get(sid)
    assert session.run_in_progress
    runner.abort_session(session.session_id)
    release.set()
    await task
    assert not service.chat.called
    assert not [s for s in session.agent.memory.steps if isinstance(s, TaskStep)]
    assert not session.run_in_progress
    assert not [e for e in session.timeline_events if e.get("kind") == "local_memory_retrieved"]


@pytest.mark.asyncio
async def test_cycle_freezes_flag_and_prepares_each_ordinary_message():
    runner, _ = make_runner()
    executor = CycleExecutor(runner, MagicMock())
    request = CycleStartRequest(cycle_run_id="memory-cycle", agent_mode=True, enable_local_memory=True,
        steps=[CycleStepRequest(type="message", message=RAW), CycleStepRequest(type="message", message=RAW)])
    record = executor.ensure_run(request)
    request.enable_local_memory = False
    _ = [e async for e in record.events(0, heartbeat_seconds=1)]
    assert [call[:2] for call in runner.local_memory_service.calls] == [(RAW, True), (RAW, True)]
    await executor.shutdown()


def test_context_validator_uses_frozen_native_schema_template_and_provider_budget(monkeypatch):
    from backend.compact.tokenizer import TokenCounter
    runner, _ = make_runner("basic_agent", "qwen35-native")
    runner.config.sglang.max_context_length = 100000
    session = runner.get_or_create_session("123e4567-e89b-12d3-a456-426614174111", None)
    seen = []
    class Tokenizer:
        def apply_chat_template(self, messages, **kwargs):
            seen.append((messages, kwargs))
            return [0] * (200000 if "oversized" in str(messages) else 100)
    monkeypatch.setattr(TokenCounter, "get", lambda **_: SimpleNamespace(
        _use_real_tokenizer=True, _tokenizer=Tokenizer()))
    validator = runner._local_memory_context_validator(session, None, True)
    assert validator(ENRICHED) is True
    assert validator("oversized") is False
    assert seen[0][1]["tools"]
    assert seen[0][1]["add_generation_prompt"] is True
    assert seen[0][1]["enable_thinking"] is True
    assert seen[0][0][-1]["role"] == "user"
    assert seen[0][0][-1]["content"] == [{"type": "text", "text": "New task:\n" + ENRICHED}]
    assert not session.agent.memory.steps


def test_context_validator_refuses_uncertified_budget(monkeypatch):
    from backend.compact.tokenizer import TokenCounter
    runner, _ = make_runner()
    session = runner.get_or_create_session("123e4567-e89b-12d3-a456-426614174112", None)
    monkeypatch.setattr(TokenCounter, "get", lambda **_: SimpleNamespace(_use_real_tokenizer=False))
    assert runner._local_memory_context_validator(session, None, None)(ENRICHED) is False


@pytest.mark.parametrize("backend", ["sglang", "vllm"])
@pytest.mark.parametrize("use_tilde", [False, True])
def test_context_budget_uses_active_provider_custom_template_snapshot(tmp_path, monkeypatch, backend, use_tilde):
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace
    from transformers import PreTrainedTokenizerFast
    from backend.compact.tokenizer import TokenCounter
    engine = Tokenizer(WordLevel({"[UNK]": 0, "x": 1}, unk_token="[UNK]"))
    engine.pre_tokenizer = Whitespace()
    tokenizer = PreTrainedTokenizerFast(tokenizer_object=engine, unk_token="[UNK]")
    tokenizer.chat_template = "{{ messages[-1].content[0].text }}"
    # The serving template expands the tail five times. Counting with the
    # tokenizer's default would incorrectly admit the ten-token candidate.
    serving_template = "{{ 'x ' * 20 }}{% for n in range(5) %}{{ messages[-1].content[0].text }} {% endfor %}"
    template_file = tmp_path / "serving.jinja"
    template_file.write_text(serving_template, encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "Documents").mkdir(exist_ok=True)
    (tmp_path / "Project").mkdir(exist_ok=True)
    runner, service = make_runner("basic_agent", "qwen35-native")
    service.active_backend = backend
    runner.config.sglang.max_context_length = 60
    runner.config.vllm.max_model_len = 60
    runner.config.inference.max_tokens = 5
    getattr(runner.config, backend).chat_template = (
        f"~/{template_file.name}" if use_tilde else str(template_file)
    )
    other_backend = "vllm" if backend == "sglang" else "sglang"
    getattr(runner.config, other_backend).chat_template = str(tmp_path / "missing-other.jinja")
    session = runner.get_or_create_session(str(uuid4()), None)
    monkeypatch.setattr(TokenCounter, "get", lambda **_: SimpleNamespace(
        _use_real_tokenizer=True, _tokenizer=tokenizer))
    validator = runner._local_memory_context_validator(session, None, False)
    assert validator("x") is True
    assert validator("x " * 10) is False
    # The frozen serving snapshot must survive edits while this runner lives.
    template_file.write_text(tokenizer.chat_template, encoding="utf-8")
    assert runner._local_memory_context_validator(session, None, False)("x " * 10) is False


def test_missing_configured_serving_template_never_uses_tokenizer_default(tmp_path, monkeypatch):
    from backend.compact.tokenizer import TokenCounter
    runner, _ = make_runner()
    runner.config.sglang.chat_template = str(tmp_path / "absent.jinja")
    session = runner.get_or_create_session(str(uuid4()), None)
    tokenizer = SimpleNamespace(apply_chat_template=lambda *args, **kwargs: [1])
    monkeypatch.setattr(TokenCounter, "get", lambda **_: SimpleNamespace(
        _use_real_tokenizer=True, _tokenizer=tokenizer))
    assert runner._local_memory_context_validator(session, None, None)(ENRICHED) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["legacy_text", "qwen35-native"])
@pytest.mark.parametrize("profile", ["basic_agent", "manager_agent"])
async def test_prospective_task_budget_matches_actual_model_task_envelope(tmp_path, monkeypatch, protocol, profile):
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace
    from transformers import PreTrainedTokenizerFast
    from backend.compact.tokenizer import TokenCounter
    from backend.agent.canonical_messages import message_to_template
    engine = Tokenizer(WordLevel({"[UNK]": 0, "x": 1, "New": 2, "task": 3, ":": 4}, unk_token="[UNK]"))
    engine.pre_tokenizer = Whitespace()
    tokenizer = PreTrainedTokenizerFast(tokenizer_object=engine, unk_token="[UNK]")
    template_file = tmp_path / "task.jinja"
    template_file.write_text("{{ messages[-1].content[0].text }}", encoding="utf-8")
    runner, service = make_runner(profile, protocol)
    runner.config.sglang.chat_template = str(template_file)
    runner.config.sglang.max_context_length = 8
    runner.config.inference.max_tokens = 5
    session = runner.get_or_create_session(str(uuid4()), None)
    seen = []
    apply_template = tokenizer.apply_chat_template
    def record(messages, **kwargs):
        seen.append(deepcopy(messages))
        return apply_template(messages, **kwargs)
    tokenizer.apply_chat_template = record
    monkeypatch.setattr(TokenCounter, "get", lambda **_: SimpleNamespace(
        _use_real_tokenizer=True, _tokenizer=tokenizer))
    when = datetime.fromisoformat("2026-12-12T07:08:09.123456+05:30")
    validator = runner._local_memory_context_validator(session, None, False, turn_stamp=when.isoformat())
    fits = validator("x")
    assert not session.agent.memory.steps
    await runner.run_sync(session.session_id, "x", enable_local_memory=False, received_at=when)
    actual = [message_to_template(message) for message in service.chat.call_args.kwargs["messages"]]
    assert actual[-1]["content"][0]["text"].startswith("New task:\nx\n\n[Turn context]")
    assert when.isoformat() in actual[-1]["content"][0]["text"]
    assert seen[0] == actual
    # Bare x plus five reserved output tokens fits, but the actual TaskStep
    # envelope and the turn context exceed the budget.
    assert fits is False


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["coordinator_1", "coordinator_2"])
@pytest.mark.parametrize("protocol", ["legacy_text", "qwen35-native"])
async def test_routed_memory_budget_certifies_target_prefix_before_freezing(monkeypatch, source, protocol):
    from pathlib import Path
    from transformers import AutoTokenizer
    from backend.compact.tokenizer import TokenCounter, _extract_token_count
    from backend.agent.canonical_messages import message_to_template
    from backend.agent.agent_runner import ALL_TOOLS
    cfg = get_config()
    if not Path(cfg.model.model_path, "tokenizer_config.json").is_file():
        pytest.skip("configured local inference tokenizer artifact is unavailable")
    tokenizer = AutoTokenizer.from_pretrained(cfg.model.model_path, local_files_only=True, trust_remote_code=False)
    monkeypatch.setattr(TokenCounter, "get", lambda **_: SimpleNamespace(
        _use_real_tokenizer=True, _tokenizer=tokenizer))
    enriched = RAW + "\n\n[reference]\n" + "记忆：部署记录顺序固定为版本、启动参数、验证结果。" * 100
    runner, service = make_runner(source, protocol)
    runner.config.inference.max_tokens = 128
    runner.config.agent.coordinator_1_routing_max_tokens = 128
    runner.config.sglang.max_context_length = 131072
    async def prepare(raw, **kwargs):
        return SimpleNamespace(model_user_content=enriched)
    runner.local_memory_service.prepare_user_turn = prepare
    switch = ('<tool_call>\n<function=switch_agent>\n<parameter=target_agent>\nbasic_agent\n'
              '</parameter>\n</function>\n</tool_call>' if protocol == "qwen35-native" else
              '<<SWITCH_AGENT>> basic_agent')
    outputs = iter([switch, "Saved answer."])
    requests = []
    def chat(**kwargs):
        requests.append(kwargs)
        text = next(outputs)
        return iter([{"content": text}]) if kwargs.get("stream") else GenerationResult(text=text)
    service.chat.side_effect = chat
    sid = str(uuid4())
    await runner.run_sync(sid, RAW, enable_local_memory=True)
    target = requests[-1]
    assert len(requests) == 2
    configured = Path(runner.config.sglang.chat_template)
    if not configured.is_absolute():
        from backend.config import PROJECT_ROOT
        configured = PROJECT_ROOT / configured
    template = configured.read_text(encoding="utf-8")
    messages = [message_to_template(m) for m in target["messages"]]
    raw_messages = deepcopy(messages)
    for message in raw_messages:
        if isinstance(message["content"], str):
            message["content"] = message["content"].replace(enriched, RAW)
        else:
            for part in message["content"]:
                if part.get("type") == "text":
                    part["text"] = part["text"].replace(enriched, RAW)
    def count(body):
        return _extract_token_count(tokenizer.apply_chat_template(body, tools=target["tools"],
            chat_template=template, tokenize=True, add_generation_prompt=True, return_dict=False))
    raw_tokens, enriched_tokens = count(raw_messages), count(messages)
    limit = raw_tokens + 256
    assert raw_tokens + 128 <= limit < enriched_tokens + 128

    pristine, _ = make_runner(source, protocol)
    pristine.config.inference.max_tokens = 128
    pristine.config.agent.coordinator_1_routing_max_tokens = 128
    pristine.config.sglang.max_context_length = limit
    session = pristine.get_or_create_session(str(uuid4()), None)
    before = (session.agent, session.active_agent, session.receipt_clock, session.capability,
              session.event_hub, list(session.agent.memory.steps), dict(session.behavior_records))
    all_tool_bindings = [dict(vars(tool)) for tool in ALL_TOOLS]
    live_tool_bindings = [dict(vars(tool)) for tool in session.agent.tools.values()]
    budget_requests = []
    apply_template = tokenizer.apply_chat_template
    def record_template(body, **kwargs):
        budget_requests.append((deepcopy(body), deepcopy(kwargs.get("tools"))))
        return apply_template(body, **kwargs)
    tokenizer.apply_chat_template = record_template
    with patch("backend.agent.agent_runner.get_tools_from_config", side_effect=AssertionError("budget must not initialize tools")):
        validator = pristine._local_memory_context_validator(session, None, None)
        assert validator(enriched) is False
        pristine.config.sglang.max_context_length = 131072
        assert pristine._local_memory_context_validator(session, None, None)(enriched) is True
    # The production target's system/runtime and schema are present verbatim
    # in a detached target shape, rather than estimated from router metadata.
    assert any(body[0] == messages[0] and tools == target["tools"]
               for body, tools in budget_requests)
    assert before == (session.agent, session.active_agent, session.receipt_clock, session.capability,
                      session.event_hub, list(session.agent.memory.steps), dict(session.behavior_records))
    assert [dict(vars(tool)) for tool in ALL_TOOLS] == all_tool_bindings
    assert [dict(vars(tool)) for tool in session.agent.tools.values()] == live_tool_bindings
    assert [s.task for s in runner.sessions.get(sid).agent.memory.steps if isinstance(s, TaskStep)]


@pytest.mark.parametrize("profile", ["coordinator_1", "coordinator_2", "basic_agent"])
def test_budget_never_discovers_mcp_for_future_routed_profile(monkeypatch, profile):
    from backend.compact.tokenizer import TokenCounter
    from backend.agent.tool_configuration import build_business_tool_catalog, AgentToolConfigurationRequest
    from backend.mcp import MCPServerCatalog, MCPServerDescription
    from test_agent_mcp_harness import definition
    runner, _ = make_runner(profile, "qwen35-native")
    runner.mcp_runtime = SimpleNamespace(catalog=MCPServerCatalog((
        MCPServerDescription("rea", True, "r1", (definition(),), launch_fingerprint="launch"),)))
    runner.tool_catalog = build_business_tool_catalog(runner.config, mcp_catalog=runner.mcp_runtime.catalog)
    snapshot = runner.tool_catalog.resolve_candidate(AgentToolConfigurationRequest(
        schema_version=2, catalog_revision=runner.tool_catalog.catalog_revision,
        manager_agent_tools=[], basic_agent_tools=[], manager_agent_mcp_servers=[], basic_agent_mcp_servers=["rea"]))
    session = runner._create_session(str(uuid4()), "tool_calling", snapshot)
    projected = []
    def template(*args, **kwargs):
        projected.extend(kwargs.get("tools") or [])
        return [1]
    monkeypatch.setattr(TokenCounter, "get", lambda **_: SimpleNamespace(
        _use_real_tokenizer=True, _tokenizer=SimpleNamespace(apply_chat_template=template)))
    with patch("backend.agent.agent_runner.get_tools_from_config", side_effect=AssertionError("must not discover MCP")):
        assert runner._local_memory_context_validator(session, None, None)(ENRICHED) is True
    names = {tool["function"]["name"] for tool in projected}
    assert {'browse_tools', 'read_tool', 'call_mcp_tool'} <= names
    assert definition().name not in names
    assert definition().description not in str(projected)


@pytest.mark.asyncio
async def test_lifespan_binds_one_started_memory_service_and_config_uses_actual_snapshot(monkeypatch, access_security):
    import backend.main as main
    events = []
    runtime_status = {"default_enabled": False, "available": False, "status": "degraded",
        "indexed_files": 2, "indexed_chunks": 3, "last_sync": None,
        "error_code": "encoder_unavailable", "applied": {"min_similarity": .91, "top_k": 2}}
    class Service:
        active_backend = "sglang"
        def initialize(self):
            return False
        def shutdown(self):
            events.append("llm_shutdown")
    class LocalMemory:
        def __init__(self, config, *, project_root, startup_logger):
            self.config = config
            self.project_root = project_root
            self.startup_logger = startup_logger
        async def start(self):
            events.append("memory_started")
        async def shutdown(self):
            events.append("memory_shutdown")
        def status_snapshot(self):
            return deepcopy(runtime_status)
    class Runner:
        def __init__(self, **kwargs):
            events.append("runner_created")
        def cleanup_expired_sessions(self, _ttl):
            pass
    class Asr:
        def __init__(self, _cfg):
            pass
        def validate_vad(self):
            pass
        async def shutdown(self):
            pass
    cfg = deepcopy(get_config())
    cfg.cycle.enabled = False
    test_app = FastAPI()
    monkeypatch.setattr(main, "app", test_app)
    monkeypatch.setattr(main, "config", cfg)
    monkeypatch.setattr(main, "reload_config", lambda: deepcopy(cfg))
    monkeypatch.setattr(main, "get_llm_service", lambda: Service())
    monkeypatch.setattr(main, "_validate_ocr_worker_count", lambda *_: None)
    monkeypatch.setattr("backend.compact.tokenizer.TokenCounter.get", lambda **_: None)
    monkeypatch.setattr("backend.agent.agent_runner.AgentRunner", Runner)
    monkeypatch.setattr("backend.asr.service.AsrService", Asr)
    monkeypatch.setitem(sys.modules, "backend.retrieval.local_memory", SimpleNamespace(LocalMemoryService=LocalMemory))
    access_security.install(test_app)
    async with main.lifespan(test_app):
        memory = test_app.state.local_memory_service
        assert memory.startup_logger is main.logger
        assert test_app.state.agent_runner.local_memory_service is memory
        assert events.index("memory_started") < events.index("runner_created")
        result = await main.get_current_config()
        assert result["local_memory"] == runtime_status
    assert events.index("memory_shutdown") < events.index("llm_shutdown")


@pytest.mark.parametrize("stream", [False, True])
def test_request_replay_never_prepares_twice_and_changed_flag_conflicts(stream):
    runner, _ = make_runner()
    payload = {"session_id": "123e4567-e89b-12d3-a456-426614174115", "message": RAW,
        "request_id": "018f6f44-75f4-7def-b746-01a31bc3c115", "stream": stream,
        "enable_local_memory": True}
    with TestClient(app_for(runner, RequestLifecycleRegistry())) as client:
        assert client.post("/v1/agent/chat", json=payload).status_code == 200
        assert client.post("/v1/agent/chat", json=payload).status_code == 200
        assert client.post("/v1/agent/chat", json={**payload, "enable_local_memory": False}).status_code == 409
    assert len(runner.local_memory_service.calls) == 1
    session = runner.sessions.get(payload["session_id"])
    records = session.event_hub.find_payloads_by_fields({"type": "timeline_event"})
    assert len([record for record in records
        if record.payload.get("event", {}).get("kind") == "local_memory_retrieved"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("protocol", ["legacy_text", "qwen35-native"])
async def test_handoff_reuses_same_prepared_snapshot(stream, protocol):
    runner, service = make_runner("coordinator_1", protocol)
    switch = ('<tool_call>\n<function=switch_agent>\n<parameter=target_agent>\n'
              'basic_agent\n</parameter>\n</function>\n</tool_call>' if protocol == "qwen35-native" else
              '<<SWITCH_AGENT>> basic_agent')
    outputs = iter([switch, "Saved answer."])
    requests = []
    def chat(**kwargs):
        requests.append(kwargs)
        text = next(outputs)
        return iter([{"content": text}]) if kwargs.get("stream") else GenerationResult(text=text)
    service.chat.side_effect = chat
    sid = "123e4567-e89b-12d3-a456-426614174116"
    if stream:
        frames = [e async for e in runner.run_stream(sid, RAW, enable_local_memory=True)]
    else:
        await runner.run_sync(sid, RAW, enable_local_memory=True)
    session = runner.sessions.get(sid)
    assert session.current_agent_name == "basic_agent"
    assert len(runner.local_memory_service.calls) == 1
    tasks = [s.task for s in session.agent.memory.steps if isinstance(s, TaskStep)]
    assert tasks and all(ENRICHED in task for task in tasks)
    assert len(requests) == 2
    assert "[Turn context]" not in _messages_text(requests[0]["messages"][-1:])
    assert _messages_text(requests[1]["messages"][-1:]).count("[Turn context]") == 1
    assert _messages_text(requests[1]["messages"][-1:]).count("final_answer") == 1
    assert len([event for event in session.timeline_events
        if event.get("kind") == "local_memory_retrieved"]) == 1


@pytest.mark.asyncio
async def test_empty_stream_fallback_keeps_same_injected_prefix_without_retrieval():
    runner, service = make_runner()
    requests = []
    def chat(**kwargs):
        requests.append(kwargs)
        return iter([{}]) if kwargs.get("stream") else GenerationResult(text="Fallback answer.")
    service.chat.side_effect = chat
    sid = "123e4567-e89b-12d3-a456-426614174117"
    frames = [e async for e in runner.run_stream(sid, RAW, enable_local_memory=True)]
    assert any("Fallback answer." in frame for frame in frames)
    assert len(runner.local_memory_service.calls) == 1
    assert len(requests) == 2
    assert requests[0]["messages"] == requests[1]["messages"]
    assert requests[0]["tools"] == requests[1]["tools"]
    assert len(memory_events("".join(frames))) == 1


@pytest.mark.asyncio
async def test_bootstrap_uses_raw_current_text_and_does_not_duplicate_current_bubble():
    runner, _ = make_runner()
    sid = "123e4567-e89b-12d3-a456-426614174118"
    await runner.run_sync(sid, RAW, enable_local_memory=True, context_messages=[
        {"role": "user", "content": "Earlier question."},
        {"role": "assistant", "content": "Earlier answer."},
        {"role": "user", "content": RAW}])
    session = runner.sessions.get(sid)
    assert [s.task for s in session.agent.memory.steps if isinstance(s, TaskStep)] == ["Earlier question.", ENRICHED]


@pytest.mark.parametrize("stream", [False, True])
def test_pre_admission_rejection_never_prepares_or_creates_history(stream):
    runner, service = make_runner()
    with TestClient(app_for(runner, RequestLifecycleRegistry())) as client:
        response = client.post("/v1/agent/chat", json={"message": "", "stream": stream,
            "enable_local_memory": True})
    assert response.status_code == 400
    assert not runner.local_memory_service.calls
    assert not service.chat.called
    assert runner.sessions.active_count == 0


def memory_events(body):
    payloads = [json.loads(line[6:]) for line in body.splitlines()
                if line.startswith("data: ") and line[6:] != "[DONE]"]
    return [p for p in payloads if p.get("type") == "timeline_event"
            and p.get("event", {}).get("kind") == "local_memory_retrieved"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("profile", ["basic_agent", "coordinator_1"])
@pytest.mark.parametrize("protocol", ["legacy_text", "qwen35-native"])
def test_public_memory_showcase_is_frozen_bound_to_raw_user_turn_and_replayable(stream, profile, protocol):
    runner, _ = make_runner(profile, protocol)
    sid = str(uuid4())
    with TestClient(app_for(runner, RequestLifecycleRegistry())) as client:
        response = client.post("/v1/agent/chat", json={"session_id": sid, "message": RAW,
            "stream": stream, "enable_local_memory": True})
        assert response.status_code == 200, response.text
        expected = {"kind": "local_memory_retrieved", "session_id": sid, "turn_index": 1,
            "chunks": [{"text": MEMORY_TEXT}]}
        if stream:
            assert [p["event"] for p in memory_events(response.text)] == [expected]
        else:
            assert response.json()["local_memory"] == {k: v for k, v in expected.items() if k != "kind"}
        session = runner.sessions.get(sid)
        raw_turns = session.event_hub.find_payloads_by_fields({"type": "timeline_event"})
        started = [record.payload["event"] for record in raw_turns
            if record.payload.get("event", {}).get("kind") == "turn_started"]
        assert started[0]["user_content"] == RAW
        assert "preferences.md" not in json.dumps(expected)
        replay = client.get(f"/v1/session/{sid}/events")
        assert replay.status_code == 200
        assert [p["event"] for p in memory_events(replay.text)] == [expected]
        assert len(runner.local_memory_service.calls) == 1
        second = client.post("/v1/agent/chat", json={"session_id": sid, "message": "Next user turn.",
            "stream": stream, "enable_local_memory": False})
        assert second.status_code == 200
        if stream:
            assert not memory_events(second.text)
        else:
            assert "local_memory" not in second.json()
        replay_after = client.get(f"/v1/session/{sid}/events")
        assert [p["event"] for p in memory_events(replay_after.text)] == [expected]
        assert len(runner.local_memory_service.calls) == 2


@pytest.mark.parametrize("partial", [False, True])
def test_public_sync_replay_keeps_only_accepted_memory_on_transport_failure(partial):
    runner, service = make_runner()
    sid = str(uuid4())
    chunks = ([{"content": "Partial answer."}] if partial else []) + [
        {"transport_error": "upstream disconnected", "content": "Provider error."},
    ]
    service.chat.side_effect = lambda **_kwargs: iter(chunks)

    with TestClient(app_for(runner, RequestLifecycleRegistry()), raise_server_exceptions=False) as client:
        response = client.post("/v1/agent/chat", json={"session_id": sid, "message": RAW,
            "stream": False, "enable_local_memory": True})
        assert response.status_code >= 400
        replay = client.get(f"/v1/session/{sid}/events")
        assert replay.status_code == 200
        expected = [{"kind": "local_memory_retrieved", "session_id": sid, "turn_index": 1,
            "chunks": [{"text": MEMORY_TEXT}]}] if partial else []
        assert [payload["event"] for payload in memory_events(replay.text)] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("protocol", ["legacy_text", "qwen35-native"])
@pytest.mark.parametrize("partial", [False, True])
async def test_agent_retrieved_tail_tracks_provider_acceptance_before_transport_failure(stream, protocol, partial):
    runner, service = make_runner(protocol=protocol)
    sid = str(uuid4())
    await runner.run_sync(sid, "An earlier accepted task.")
    session = runner.sessions.get(sid)
    baseline = tuple(session.agent.memory.steps)
    rejection = {"transport_error": "HTTP 400", "content": "[流式生成错误] HTTP 400", "reasoning": None}
    chunks = ([{"content": "An unfinished fragment."}] if partial else []) + [rejection]
    service.chat.side_effect = lambda **_kwargs: iter(chunks)

    if stream:
        frames = [frame async for frame in runner.run_stream(sid, RAW, enable_local_memory=True)]
        payloads = [json.loads(frame[6:]) for frame in frames]
        assert any(payload["type"] == "error" for payload in payloads)
        assert not any(payload["type"] == "content" for payload in payloads)
        assert len(memory_events("".join(frames))) == int(partial)
    else:
        with pytest.raises(AgentGenerationError):
            await runner.run_sync(sid, RAW, enable_local_memory=True)

    assert all(actual is before for actual, before in zip(session.agent.memory.steps, baseline, strict=False))
    assert [step.task for step in session.agent.memory.steps if isinstance(step, TaskStep)] == [
        "An earlier accepted task.", ENRICHED if partial else RAW,
    ]
    assert sum(event.get("kind") == "local_memory_retrieved" for event in session.timeline_events) == int(partial)


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_stop_during_provider_stream_retains_only_accepted_memory(partial):
    runner, service = make_runner()
    sid = str(uuid4())
    await runner.run_sync(sid, "Earlier task.")
    session = runner.sessions.get(sid)
    baseline = tuple(session.agent.memory.steps)

    def response(**kwargs):
        assert ENRICHED in str(kwargs["messages"][-1].content).replace("\\n", "\n")
        if partial:
            yield {"reasoning": "Partial response."}
        assert runner.abort_session(sid)
        yield {"aborted": True}

    service.chat.side_effect = response
    frames = [event async for event in runner.run_stream(sid, RAW, enable_local_memory=True)]
    await asyncio.wait_for(asyncio.to_thread(session.wait_for_run_scopes, session.capture_active_run_scopes()), 2)

    assert len(memory_events("".join(frames))) == int(partial)
    assert all(actual is before for actual, before in zip(session.agent.memory.steps, baseline, strict=False))
    assert [step.task for step in session.agent.memory.steps if isinstance(step, TaskStep)] == [
        "Earlier task.", ENRICHED if partial else RAW,
    ]


@pytest.mark.asyncio
async def test_agent_task_log_uses_raw_text_while_the_model_receives_retrieved_memory(capsys):
    runner, service = make_runner()
    sid = str(uuid4())
    await runner.run_sync(sid, "An earlier accepted task.")
    capsys.readouterr()
    await runner.run_sync(sid, RAW, enable_local_memory=True)
    output = capsys.readouterr().out
    assert RAW in output
    assert MEMORY_TEXT not in output
    assert ENRICHED in str(service.chat.call_args.kwargs["messages"][-1].content).replace("\\n", "\n")


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["legacy_text", "qwen35-native"])
@pytest.mark.parametrize("partial", [False, True])
async def test_routing_transport_failure_freezes_the_task_only_after_a_positive_delta(protocol, partial):
    runner, service = make_runner("coordinator_1", protocol)
    sid = str(uuid4())
    rejection = {"transport_error": "upstream disconnected", "content": "Provider error."}
    frames = ([{"reasoning": "Some partial reasoning."}] if partial else []) + [rejection]
    service.chat.side_effect = lambda **_kwargs: iter(frames)
    events = []

    with pytest.raises(RuntimeError, match="upstream disconnected"):
        async for event in runner.run_stream(sid, RAW, enable_local_memory=True):
            events.append(event)

    session = runner.sessions.get(sid)
    tasks = [step for step in session.agent.memory.steps if isinstance(step, TaskStep)]
    assert len(tasks) == int(partial)
    assert len(memory_events("".join(events))) == int(partial)
    if partial and protocol == "qwen35-native":
        assert tasks[0].canonical_routing_tail is True
        assert tasks[0].task == service.chat.call_args.kwargs["messages"][-1].content[-1]["text"]
    elif partial:
        assert tasks[0].task == ENRICHED


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_routing_stop_retains_only_pre_stop_accepted_memory(partial):
    runner, service = make_runner("coordinator_1", "qwen35-native")
    sid = str(uuid4())

    def response(**kwargs):
        if partial:
            yield {"reasoning": "Partial response."}
        assert runner.abort_session(sid)
        yield {"aborted": True}

    service.chat.side_effect = response
    frames = [event async for event in runner.run_stream(sid, RAW, enable_local_memory=True)]
    session = runner.sessions.get(sid)
    await asyncio.wait_for(asyncio.to_thread(session.wait_for_run_scopes, session.capture_active_run_scopes()), 2)
    tasks = [step for step in session.agent.memory.steps if isinstance(step, TaskStep)]
    assert len(tasks) == int(partial)
    assert len(memory_events("".join(frames))) == int(partial)
    if partial:
        assert tasks[0].task == service.chat.call_args.kwargs["messages"][-1].content[-1]["text"]
        assert tasks[0].canonical_routing_tail is True


@pytest.mark.asyncio
async def test_cycle_memory_showcase_survives_hidden_steps_with_message_path():
    runner, _ = make_runner()
    executor = CycleExecutor(runner, MagicMock())
    record = executor.ensure_run(CycleStartRequest(cycle_run_id=str(uuid4()),
        agent_mode=True, show_agent_steps=False, enable_local_memory=True,
        steps=[CycleStepRequest(type="message", message=RAW), CycleStepRequest(type="message", message=RAW)]))
    frames = [frame async for frame in record.events(0, heartbeat_seconds=1)]
    events = memory_events("".join(frames))
    assert len(events) == 2
    assert [event["path"] for event in events] == [[0], [1]]
    assert all(event["event"]["chunks"] == [{"text": MEMORY_TEXT}] for event in events)
    assert all(event["event"]["turn_index"] == 0 for event in events)
    replay = [frame async for frame in record.events(0, heartbeat_seconds=1)]
    assert memory_events("".join(replay)) == events
    assert len(runner.local_memory_service.calls) == 2
    await executor.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["disabled", "unready", "no_match", "timeout", "context_budget_unavailable"])
@pytest.mark.parametrize("stream", [False, True])
async def test_no_selected_memory_never_creates_showcase(status, stream):
    runner, _ = make_runner()
    async def prepare(raw, **kwargs):
        return SimpleNamespace(raw_user_text=raw, model_user_content=raw,
            status=status, sources=(), memory_texts=())
    runner.local_memory_service.prepare_user_turn = prepare
    sid = str(uuid4())
    if stream:
        frames = [frame async for frame in runner.run_stream(sid, RAW, enable_local_memory=True)]
        assert not memory_events("".join(frames))
    else:
        result = await runner.run_sync(sid, RAW, enable_local_memory=True)
        assert "local_memory" not in result
    assert not [e for e in runner.sessions.get(sid).timeline_events
                if e.get("kind") == "local_memory_retrieved"]


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["legacy_text", "qwen35-native"])
async def test_new_text_only_memory_does_not_rewrite_accepted_source_bearing_history(protocol):
    runner, _ = make_runner("basic_agent", protocol)
    session = runner.get_or_create_session(str(uuid4()), None)
    old_task = 'Old accepted question.\n[reference]\n{"source":"private/preferences.md","lines":[3,5],"text":"old quoted text"}'
    session.agent.memory.steps.append(TaskStep(task=old_task))
    session.has_run = True
    await runner.run_sync(session.session_id, RAW, enable_local_memory=True)
    tasks = [step.task for step in session.agent.memory.steps if isinstance(step, TaskStep)]
    assert tasks == [old_task, ENRICHED]


def _messages_text(messages) -> str:
    parts = []
    for message in messages:
        content = getattr(message, "content", None)
        if content is None and isinstance(message, dict):
            content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
    return "\n".join(parts)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("profile", ["basic_agent", "coordinator_1"])
@pytest.mark.parametrize("protocol", ["legacy_text", "qwen35-native"])
async def test_clear_historical_memories_clears_prior_agent_turns_on_new_retrieval(stream, profile, protocol):
    runner, service = make_runner(profile, protocol)
    captured = []
    suffixes = {
        "First task.": '\n\n[Local memory reference]\n{"text":"mem-one"}\n[End of local memory reference]',
        "Second task.": '\n\n[Local memory reference]\n{"text":"mem-two"}\n[End of local memory reference]',
        "Third task.": "",
    }

    async def prepare(raw, *, enabled, **kwargs):
        suffix = suffixes.get(raw, "") if enabled else ""
        if enabled and suffix:
            return SimpleNamespace(
                raw_user_text=raw,
                model_user_content=raw + suffix,
                status="matched",
                sources=(MemorySource("notes.md", 1, 2),),
                memory_texts=(f"chunk-{raw}",),
            )
        return SimpleNamespace(
            raw_user_text=raw,
            model_user_content=raw,
            status="no_match" if enabled else "disabled",
            sources=(),
            memory_texts=(),
        )

    runner.local_memory_service.config = SimpleNamespace(
        enabled=True,
        retrieval=SimpleNamespace(clear_historical_memories=True),
    )
    runner.local_memory_service.prepare_user_turn = prepare

    def chat(**kwargs):
        captured.append(deepcopy(kwargs["messages"]))
        if kwargs.get("stream"):
            return iter([{"content": "Saved answer."}])
        return GenerationResult(text="Saved answer.")

    service.chat.side_effect = chat
    sid = str(uuid4())

    async def run_turn(text, *, enable_local_memory=True):
        if stream:
            _ = [e async for e in runner.run_stream(sid, text, enable_local_memory=enable_local_memory)]
        else:
            await runner.run_sync(sid, text, enable_local_memory=enable_local_memory)
        session = runner.sessions.get(sid)
        await asyncio.wait_for(
            asyncio.to_thread(session.wait_for_run_scopes, session.capture_active_run_scopes()),
            2,
        )
        return session

    session = await run_turn("First task.", enable_local_memory=True)
    assert any("mem-one" in step.task for step in session.agent.memory.steps if isinstance(step, TaskStep))
    session.last_compactable_llm_messages = [{"role": "user", "content": "stale-mem-one"}]

    calls_before_t2 = len(captured)
    await run_turn("Second task.", enable_local_memory=True)
    t2_prompt = "\n".join(_messages_text(msgs) for msgs in captured[calls_before_t2:])
    assert "First task." in t2_prompt
    assert "mem-one" not in t2_prompt
    assert "Second task." in t2_prompt
    assert "mem-two" in t2_prompt
    tasks = [step.task for step in session.agent.memory.steps if isinstance(step, TaskStep)]
    assert all("mem-one" not in task for task in tasks)
    assert any("mem-two" in task for task in tasks)
    assert session.last_compactable_llm_messages is None or "stale-mem-one" not in str(session.last_compactable_llm_messages)
    retrieved_events = [e for e in session.timeline_events if e.get("kind") == "local_memory_retrieved"]
    assert len(retrieved_events) == 2
    boundaries = session.behavior_records.get("prefix_boundaries") or []
    assert any(item.get("reason") == "local_memory_historical_omission" for item in boundaries)

    calls_before_t3 = len(captured)
    await run_turn("Third task.", enable_local_memory=True)
    t3_prompt = "\n".join(_messages_text(msgs) for msgs in captured[calls_before_t3:])
    assert "Second task." in t3_prompt
    assert "mem-two" not in t3_prompt
    assert "Third task." in t3_prompt
    tasks_after_t3 = [step.task for step in session.agent.memory.steps if isinstance(step, TaskStep)]
    assert all("mem-two" not in task for task in tasks_after_t3)
    assert len([e for e in session.timeline_events if e.get("kind") == "local_memory_retrieved"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("clear_flag,turn2_enabled,expect_turn1_kept", [
    (False, True, True),
    (True, False, True),
])
async def test_clear_historical_memories_preserves_history_when_disabled_or_turn_off(
    clear_flag, turn2_enabled, expect_turn1_kept
):
    runner, _ = make_runner("basic_agent", "qwen35-native")
    runner.local_memory_service.config = SimpleNamespace(
        enabled=True,
        retrieval=SimpleNamespace(clear_historical_memories=clear_flag),
    )
    sid = str(uuid4())
    await runner.run_sync(sid, RAW, enable_local_memory=True)
    await runner.run_sync(sid, "Follow up.", enable_local_memory=turn2_enabled)
    session = runner.sessions.get(sid)
    tasks = [step.task for step in session.agent.memory.steps if isinstance(step, TaskStep)]
    assert (tasks[0] == ENRICHED) is expect_turn1_kept


@pytest.mark.asyncio
async def test_clear_historical_memories_not_committed_on_preaccept_error_or_abort():
    runner, service = make_runner("basic_agent", "qwen35-native")
    runner.local_memory_service.config = SimpleNamespace(
        enabled=True,
        retrieval=SimpleNamespace(clear_historical_memories=True),
    )
    sid = str(uuid4())
    await runner.run_sync(sid, RAW, enable_local_memory=True)
    session = runner.sessions.get(sid)
    assert [s.task for s in session.agent.memory.steps if isinstance(s, TaskStep)] == [ENRICHED]

    def fail_before_accept(**kwargs):
        raise RuntimeError("upstream rejected")

    service.chat.side_effect = fail_before_accept
    _ = [e async for e in runner.run_stream(sid, "Turn two.", enable_local_memory=True)]
    await asyncio.wait_for(
        asyncio.to_thread(session.wait_for_run_scopes, session.capture_active_run_scopes()),
        2,
    )
    assert [s.task for s in session.agent.memory.steps if isinstance(s, TaskStep)][0] == ENRICHED


@pytest.mark.asyncio
async def test_clear_historical_memories_survives_vision_placeholder_replacement():
    from PIL import Image
    from backend.vision.history_omission import (
        commit_agent_history_image_omission,
        stage_agent_history_image_omission,
    )

    runner, service = make_runner("basic_agent", "qwen35-native")
    runner.local_memory_service.config = SimpleNamespace(
        enabled=True,
        retrieval=SimpleNamespace(clear_historical_memories=True),
    )
    sid = str(uuid4())
    await runner.run_sync(sid, RAW, enable_local_memory=True)
    session = runner.sessions.get(sid)
    first_task = next(step for step in session.agent.memory.steps if isinstance(step, TaskStep))
    first_task.task_images = [Image.new("RGB", (8, 8), "red")]

    staged = stage_agent_history_image_omission(session, None, omit_history=True)
    assert staged.replacements
    commit_agent_history_image_omission(session, staged)
    replaced = next(step for step in session.agent.memory.steps if isinstance(step, TaskStep))
    assert getattr(replaced, "_local_memory_cleared_task", None) == RAW
    assert replaced._turn_context_block == first_task._turn_context_block

    await runner.run_sync(sid, "Next turn.", enable_local_memory=True)
    tasks = [step for step in session.agent.memory.steps if isinstance(step, TaskStep)]
    assert tasks[0].task == RAW
    assert getattr(tasks[0], "historical_image_placeholder", "")
    assert tasks[1].task == ENRICHED
    assert first_task._turn_context_block in _messages_text(service.chat.call_args.kwargs["messages"])
