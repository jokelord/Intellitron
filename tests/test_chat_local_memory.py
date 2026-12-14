"""Ordinary Chat freezes local-memory tails independently from UI projections."""
import asyncio
import base64
import io
from datetime import datetime
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.requests import Request

from backend.api.chat import ChatCompletionRequest, create_chat_completion, router
from backend.api.chat_session_store import ChatSessionStore
from backend.config import get_config
from backend.llm_service import GenerationResult, abort_request
from backend.compact.types import CompactEvent
from backend.request_lifecycle import RequestLifecycleRegistry
from backend.retrieval.contracts import PreparedUserTurn
from backend.session_hub_runtime import SessionHubRuntime

RAW = "Use my deployment format."
SUFFIX = '\n\n[reference]\n{"text":"version, flags, checks"}'
QUOTED = "version, flags, checks"


def memory_text(message):
    """Check the receipt separately so existing memory assertions stay exact."""
    if message.role != "user":
        return message.content
    text, separator, stamp = message.content.rpartition(
        "\n\n[Turn context]\nThe server received this user message at "
    )
    assert separator and stamp.endswith(".\n[/Turn context]")
    assert datetime.fromisoformat(stamp.removesuffix(".\n[/Turn context]")).utcoffset() is not None
    return text


class Memory:
    def __init__(self):
        self.calls = []
    async def prepare_user_turn(self, raw, *, enabled, **kwargs):
        self.calls.append((raw, enabled, kwargs))
        if not enabled or not raw.strip():
            return PreparedUserTurn(raw, raw, "disabled")
        return PreparedUserTurn(raw, raw + SUFFIX, "matched", memory_texts=(QUOTED,))


class Service:
    is_ready = True
    active_backend = "sglang"
    def __init__(self):
        self.config = deepcopy(get_config())
        self.calls = []
    async def chat_stream_async(self, **kwargs):
        self.calls.append(deepcopy(kwargs))
        yield {"content": "Answer."}
    async def chat_async(self, **kwargs):
        self.calls.append(deepcopy(kwargs))
        return GenerationResult(text="Answer.")


def app_for(memory):
    app = FastAPI()
    app.include_router(router)
    from backend.api.session_hub import router as hub_router
    from backend.api.compact import router as compact_router
    app.include_router(hub_router)
    app.include_router(compact_router)
    app.state.request_lifecycle_registry = RequestLifecycleRegistry()
    app.state.session_hub_runtime = SessionHubRuntime()
    app.state.chat_session_store = ChatSessionStore()
    app.state.compact_orchestrator = None
    app.state.local_memory_service = memory
    return app


def wire(sid, stream=True, enabled=True, messages=None):
    return {"session_id": sid, "request_id": str(uuid4()), "stream": stream,
        "enable_local_memory": enabled, "messages": messages or [
            {"role": "system", "content": "Stable system."}, {"role": "user", "content": RAW}]}


@pytest.mark.parametrize("value", ["true", "false", 0, 1, None, [], {}])
def test_chat_memory_flag_is_strict_boolean(value):
    with pytest.raises(ValidationError):
        ChatCompletionRequest(messages=[], enable_local_memory=value)


@pytest.mark.parametrize("stream", [False, True])
def test_chat_injects_once_keeps_raw_bubble_and_frozen_historical_ref(stream):
    memory, service = Memory(), Service()
    app = app_for(memory)
    sid = "chat-memory-" + uuid4().hex
    first = wire(sid, stream)
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        response = client.post("/v1/chat/completions", json=first)
        assert response.status_code == 200, response.text
        assert memory_text(service.calls[0]["messages"][-1]) == RAW + SUFFIX
        assert service.calls[0]["messages"][0].content == "Stable system."
        assert len(memory.calls) == 1
        record = app.state.chat_session_store.get(sid)
        events = record.hub.find_payloads_by_fields({"type": "timeline_event"})
        started = [r.payload["event"] for r in events if r.payload["event"]["kind"] == "turn_started"]
        retrieved = [r.payload["event"] for r in events if r.payload["event"]["kind"] == "local_memory_retrieved"]
        assert started[0]["user_content"] == RAW
        assert len(retrieved) == 1
        assert retrieved[0]["chunks"] == [{"text": QUOTED}]
        assert retrieved[0]["turn_index"] == 1
        assert client.post("/v1/chat/completions", json=first).status_code == 200
        assert len(memory.calls) == 1
        assert client.post("/v1/chat/completions", json={**first, "enable_local_memory": False}).status_code == 409
        second = wire(sid, stream, False, [first["messages"][0],
            {"role": "user", "content": RAW, "metadata": {"chat_turn_ref": f"chat:{sid}:1:user"}},
            {"role": "assistant", "content": "Answer."}, {"role": "user", "content": RAW}])
        assert client.post("/v1/chat/completions", json=second).status_code == 200
        assert service.calls[-1]["messages"][1].content == service.calls[0]["messages"][-1].content
        assert memory_text(service.calls[-1]["messages"][-1]) == RAW
        replay = client.get(f"/v1/session/{sid}/events")
        assert replay.status_code == 200
        assert replay.text.count('"kind": "local_memory_retrieved"') == 1
        assert app.state.chat_session_store.pop(sid) is record
        assert not record.local_memory_source_turns()
        assert not record.local_memory_bootstrap_snapshot()


@pytest.mark.parametrize("stream", [False, True])
def test_chat_missing_or_duplicate_ref_does_not_silently_lose_accepted_tail(stream):
    memory, service = Memory(), Service()
    app, sid = app_for(memory), "chat-ref-" + uuid4().hex
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        assert client.post("/v1/chat/completions", json=wire(sid, stream)).status_code == 200
        history = [{"role": "user", "content": RAW}, {"role": "assistant", "content": "Answer."},
            {"role": "user", "content": "Next question."}]
        assert client.post("/v1/chat/completions", json=wire(sid, stream, False, history)).status_code == 409
        ref = {"chat_turn_ref": f"chat:{sid}:1:user"}
        history[0]["metadata"] = ref
        history.insert(1, deepcopy(history[0]))
        assert client.post("/v1/chat/completions", json=wire(sid, stream, False, history)).status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_pending_stop_during_chat_lookup_prevents_model_and_canonical_commit(stream):
    memory, service = Memory(), Service()
    entered, release = asyncio.Event(), asyncio.Event()
    async def blocked(raw, **kwargs):
        entered.set()
        await release.wait()
        return PreparedUserTurn(raw, raw + SUFFIX, "matched", memory_texts=(QUOTED,))
    memory.prepare_user_turn = blocked
    app, sid = app_for(memory), "chat-stop-" + uuid4().hex
    payload = wire(sid, stream)
    raw_request = Request({"type": "http", "app": app, "method": "POST", "path": "/v1/chat/completions", "headers": []})
    with patch("backend.api.chat.get_llm_service", return_value=service):
        call = asyncio.create_task(create_chat_completion(ChatCompletionRequest(**payload), raw_request))
        if stream:
            response = await call
        await asyncio.wait_for(entered.wait(), 2)
        abort_request(payload["request_id"])
        release.set()
        if stream:
            _ = [line async for line in response.body_iterator]
        else:
            await call
    assert not service.calls
    record = app.state.chat_session_store.get(sid)
    assert not [r for r in record.hub.find_payloads_by_fields({"type": "timeline_event"})
                if r.payload["event"]["kind"] == "local_memory_retrieved"]


@pytest.mark.parametrize("stream", [False, True])
def test_compact_uses_accepted_memory_and_commits_exact_replacement_boundary(stream):
    memory, service = Memory(), Service()
    app, sid = app_for(memory), "chat-compact-" + uuid4().hex
    captured = []
    class Compact:
        async def run_compact(self, req):
            captured.append(req)
            yield CompactEvent.completed("summary-local-memory", "Summary.")
    app.state.compact_orchestrator = Compact()
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        assert client.post("/v1/chat/completions", json=wire(sid, stream)).status_code == 200
        historical = {"role": "user", "content": RAW, "metadata": {"chat_turn_ref": f"chat:{sid}:1:user"}}
        compact = client.post("/v1/compact/run", json={"mode": "chat", "session_id": sid,
            "messages": [{"role": "system", "content": "Stable system."}, historical,
                         {"role": "assistant", "content": "Answer."}]})
        assert compact.status_code == 200, compact.text
        assert captured[0].body_messages[1].content == service.calls[0]["messages"][-1].content
        missing = wire(sid, stream, False, [{"role": "user", "content": "Unrelated new question."}])
        assert client.post("/v1/chat/completions", json=missing).status_code == 409
        compacted = wire(sid, stream, False, [
            {"role": "system", "content": "Stable system."},
            {**historical, "metadata": {**historical["metadata"], "pre_compact": True}},
            {"role": "system", "content": "Summary.", "metadata": {
                "compact_summary": True, "summary_id": "summary-local-memory"}},
            {"role": "user", "content": "New question."}])
        assert client.post("/v1/chat/completions", json=compacted).status_code == 200
        assert not any(SUFFIX in str(message.content) for message in service.calls[-1]["messages"])
        resurrect = deepcopy(compacted)
        resurrect["request_id"] = str(uuid4())
        resurrect["messages"].insert(-1, historical)
        assert client.post("/v1/chat/completions", json=resurrect).status_code == 409


@pytest.mark.parametrize("frames", [[{}], [{"content": "", "usage": {"prompt_tokens": 1}}], []])
def test_valid_empty_chat_stream_keeps_accepted_tail(frames):
    memory, service = Memory(), Service()
    async def empty(**kwargs):
        service.calls.append(deepcopy(kwargs))
        for frame in frames:
            yield frame
    service.chat_stream_async = empty
    app, sid = app_for(memory), "chat-empty-" + uuid4().hex
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        response = client.post("/v1/chat/completions", json=wire(sid))
        assert response.status_code == 200
        assert response.text.count('"kind": "local_memory_retrieved"') == 1
        replay = client.get(f"/v1/session/{sid}/events")
        assert replay.text.count('"kind": "local_memory_retrieved"') == 1
        following = wire(sid, True, False, [
            {"role": "user", "content": RAW, "metadata": {"chat_turn_ref": f"chat:{sid}:1:user"}},
            {"role": "assistant", "content": ""}, {"role": "user", "content": "Next."}])
        assert client.post("/v1/chat/completions", json=following).status_code == 200
        assert service.calls[-1]["messages"][0].content == service.calls[0]["messages"][-1].content


def image_url():
    from PIL import Image
    buffer = io.BytesIO()
    Image.new("RGB", (48, 32), "blue").save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


@pytest.mark.parametrize("stream", [False, True])
def test_chat_multimodal_preserves_parts_resizes_before_model_and_keeps_image_only_raw(stream):
    from PIL import Image
    memory, service = Memory(), Service()
    service.config.model.max_image_dimension = 16
    app, sid = app_for(memory), "chat-image-" + uuid4().hex
    parts = [{"type": "image_url", "image_url": {"url": image_url()}}, {"type": "text", "text": RAW}]
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        assert client.post("/v1/chat/completions", json=wire(sid, stream, True,
            [{"role": "user", "content": parts}])).status_code == 200
        sent = service.calls[-1]["messages"][-1].content
        assert sent[1] == {"type": "text", "text": RAW + SUFFIX}
        with Image.open(io.BytesIO(base64.b64decode(sent[0]["image_url"]["url"].split(",", 1)[1]))) as image:
            assert max(image.size) == 16
        only_image = wire("chat-image-only-" + uuid4().hex, stream, True,
            [{"role": "user", "content": [parts[0]]}])
        assert client.post("/v1/chat/completions", json=only_image).status_code == 200
        assert service.calls[-1]["messages"][-1].content[0]["type"] == "image_url"
        assert len(service.calls[-1]["messages"][-1].content) == 2
        assert service.calls[-1]["messages"][-1].content[-1]["text"].startswith("[Turn context]\n")
        assert sent[-1]["text"].startswith("[Turn context]\n")
        image_only_input = service.calls[-1]["messages"][-1]
        image_sid = only_image["session_id"]
        # Hub recovery supplies an empty text part for an image-only user bubble.
        replay = wire(image_sid, stream, False, [
            {"role": "user", "content": [parts[0], {"type": "text", "text": ""}],
             "metadata": {"chat_turn_ref": f"chat:{image_sid}:1:user"}},
            {"role": "assistant", "content": "Answer."},
            {"role": "user", "content": "Again."},
        ])
        assert client.post("/v1/chat/completions", json=replay).status_code == 200
        assert service.calls[-1]["messages"][0] == image_only_input


@pytest.mark.asyncio
async def test_chat_async_forwards_optional_request_id_to_real_worker():
    from backend.llm_service import LLMService
    service = object.__new__(LLMService)
    captured = []
    def chat(**kwargs):
        captured.append(kwargs)
        return GenerationResult(text="ok")
    service.chat = chat
    await service.chat_async(messages=[], request_id="sync-request-id", preserve_prompt_shape=True)
    assert captured[0]["request_id"] == "sync-request-id"
    assert captured[0]["preserve_prompt_shape"] is True


def test_vision_omission_then_hub_replay_retains_frozen_memory_and_canonical_placeholder():
    memory, service = Memory(), Service()
    app, sid = app_for(memory), "chat-vision-" + uuid4().hex
    original = [{"type": "image_url", "image_url": {"url": image_url()}}, {"type": "text", "text": RAW}]
    placeholder = "[historical images omitted: count=1; sources=camera_1; relative_range=0.00..0.00s]"
    ref = {"chat_turn_ref": f"chat:{sid}:1:user"}
    metadata = {"history_image_policy": "aggregate_prior_image_blocks", "manual_image_count": 0,
        "source_count": 0, "retained_tick_count": 0, "binding": {"page_generation": 7,
        "mode": "chat", "top_level_context_id": sid, "automation_task_id": "task_01J0123456789ABCDEFGH",
        "capture_cycle_id": "cycle_01J0123456789ABCDEFG"}}
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        assert client.post("/v1/chat/completions", json=wire(sid, True, True,
            [{"role": "user", "content": original}])).status_code == 200
        second = wire(sid, True, False, [{"role": "user", "metadata": ref, "content": [
            {"type": "text", "text": placeholder}, {"type": "text", "text": RAW}]},
            {"role": "assistant", "content": "Answer."}, {"role": "user", "content": "Next."}])
        second["vision_automation"] = metadata
        assert client.post("/v1/chat/completions", json=second).status_code == 200
        canonical = deepcopy(service.calls[-1]["messages"][0].content)
        replay = wire(sid, True, False, [{"role": "user", "metadata": ref, "content": [
            {"type": "text", "text": RAW}, {"type": "text", "text":
             "[historical images omitted: count=1; sources=none; relative_range=unavailable]"}]},
            {"role": "assistant", "content": "Answer."}, {"role": "user", "content": "Next."},
            {"role": "assistant", "content": "Answer."}, {"role": "user", "content": "After reload."}])
        response = client.post("/v1/chat/completions", json=replay)
        assert response.status_code == 200, response.text
        assert service.calls[-1]["messages"][0].content == canonical


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("first_role", ["user", "assistant"])
def test_chat_history_window_anchor_is_validated_and_echoed_without_entering_prompt(stream, first_role):
    memory, service = Memory(), Service()
    app, sid = app_for(memory), "chat-anchor-" + uuid4().hex
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        assert client.post("/v1/chat/completions", json=wire(sid, stream, False)).status_code == 200
        anchor = f"chat:{sid}:1:{first_role}"
        previous = [{"role": first_role, "content": RAW if first_role == "user" else "Answer.",
            "metadata": {"chat_turn_ref" if first_role == "user" else "chat_message_ref": anchor}}]
        if first_role == "user":
            previous.append({"role": "assistant", "content": "Answer."})
        next_request = wire(sid, stream, True, [*previous, {"role": "user", "content": "Next."}])
        next_request["chat_history_start_ref"] = anchor
        assert client.post("/v1/chat/completions", json=next_request).status_code == 200
        record = app.state.chat_session_store.get(sid)
        retrieved = [r.payload["event"] for r in record.hub.find_payloads_by_fields({"type": "timeline_event"})
            if r.payload["event"]["kind"] == "local_memory_retrieved"]
        assert retrieved[0]["history_start_ref"] == anchor
        assert "chat_history_start_ref" not in str(service.calls[-1]["messages"])
        invalid = deepcopy(next_request)
        invalid["request_id"] = str(uuid4())
        invalid["chat_history_start_ref"] = f"chat:foreign-session:1:{first_role}"
        assert client.post("/v1/chat/completions", json=invalid).status_code == 409
        assert len(memory.calls) == 2


def test_unidentifiable_historical_window_skips_enrichment_without_rewriting_legacy_history():
    memory, service = Memory(), Service()
    app, sid = app_for(memory), "chat-unanchored-" + uuid4().hex
    history = [{"role": "user", "content": "Old unreferenced user."},
        {"role": "assistant", "content": "Old answer."}, {"role": "user", "content": RAW}]
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        assert client.post("/v1/chat/completions", json=wire(sid, True, True, history)).status_code == 200
        assert not memory.calls
        sent = service.calls[0]["messages"]
        assert [message.content for message in sent[:-1]] == [item["content"] for item in history[:-1]]
        assert memory_text(sent[-1]) == RAW


@pytest.mark.parametrize("role", ["user", "assistant"])
def test_first_chat_bootstrap_history_can_retrieve_with_opaque_window_anchor(role):
    memory, service = Memory(), Service()
    app, sid = app_for(memory), "chat-bootstrap-" + uuid4().hex
    anchor = f"chat:{sid}:bootstrap:old-ui-message:{role}"
    history = [{"role": role, "content": "Imported raw history.", "metadata": {"chat_message_ref": anchor}},
        {"role": "user", "content": RAW}]
    request = {**wire(sid, True, True, history), "chat_history_start_ref": anchor}
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        response = client.post("/v1/chat/completions", json=request)
        assert response.status_code == 200
        assert service.calls[0]["messages"][0].content == "Imported raw history."
        assert memory_text(service.calls[0]["messages"][-1]) == RAW + SUFFIX
        assert len(memory.calls) == 1
        assert anchor in response.text


@pytest.mark.parametrize("backend", ["sglang", "vllm"])
@pytest.mark.parametrize("use_tilde", [False, True])
def test_chat_budget_uses_actual_configured_template_and_output_reserve(tmp_path, monkeypatch, backend, use_tilde):
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace
    from transformers import PreTrainedTokenizerFast
    from backend.api.chat_local_memory import _context_validator
    from backend.compact.tokenizer import TokenCounter
    from backend.llm_service import Message
    engine = Tokenizer(WordLevel({"[UNK]": 0, "x": 1}, unk_token="[UNK]"))
    engine.pre_tokenizer = Whitespace()
    tokenizer = PreTrainedTokenizerFast(tokenizer_object=engine, unk_token="[UNK]")
    tokenizer.chat_template = "{{ messages[-1].content }}"
    template = tmp_path / "serving.jinja"
    template.write_text("{{ 'x ' * 20 }}{% for n in range(5) %}{{ messages[-1].content }} {% endfor %}", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    service = Service()
    service.active_backend = backend
    service.config.sglang.max_context_length = 60
    service.config.vllm.max_model_len = 60
    getattr(service.config, backend).chat_template = (
        f"~/{template.name}" if use_tilde else str(template)
    )
    monkeypatch.setattr(TokenCounter, "get", lambda: SimpleNamespace(
        _use_real_tokenizer=True, _tokenizer=tokenizer))
    fits = _context_validator(service, [Message(role="user", content="x")], None, 5, False)
    assert fits("x") is True
    with_receipt = _context_validator(service, [Message(role="user", content="x")], None, 5, False,
                                      turn_block="[Turn context]\nA long receipt here.\n[/Turn context]")
    assert with_receipt("x") is False
    assert fits("x " * 10) is False
    template.write_text(tokenizer.chat_template, encoding="utf-8")
    assert _context_validator(service, [Message(role="user", content="x")], None, 5, False)("x " * 10) is False


@pytest.mark.parametrize("stream", [False, True])
def test_preaccept_transport_failure_does_not_commit_memory_tail(stream):
    memory, service = Memory(), Service()
    async def fail_stream(**kwargs):
        raise RuntimeError("rejected before provider acceptance")
        yield {}
    async def fail_sync(**kwargs):
        raise RuntimeError("rejected before provider acceptance")
    service.chat_stream_async, service.chat_async = fail_stream, fail_sync
    app, sid = app_for(memory), "chat-failure-" + uuid4().hex
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        response = client.post("/v1/chat/completions", json=wire(sid, stream))
        assert response.status_code == (200 if stream else 500)
        assert app.state.chat_session_store.get(sid).local_memory_source_turns() == frozenset()


@pytest.mark.parametrize("backend", ["sglang", "vllm"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [400, 200])
def test_real_provider_rejection_never_commits_or_displays_chat_memory(monkeypatch, backend, stream, status):
    from backend.llm_service import LLMService, SGLangProvider, VLLMProvider
    class Rejected:
        status_code = status
        text = "fixture rejection before inference"
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return self.text.encode()
        def json(self): return {"error": {"message": self.text}}
        def close(self): pass
        def iter_text(self):
            yield 'data: {"error": {"message": "fixture rejection before inference", "type": "BadRequestError"}}\n\n'
            yield 'data: [DONE]\n\n'
    class Transport:
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def stream(self, *args, **kwargs): return Rejected()
        def post(self, *args, **kwargs): return Rejected()
    monkeypatch.setattr("httpx.Client", Transport)
    memory = Memory()
    service = LLMService(deepcopy(get_config()))
    service._provider = (SGLangProvider if backend == "sglang" else VLLMProvider)(service.config)
    service._provider._loaded = True
    service._active_backend = backend
    app, sid = app_for(memory), "chat-http-reject-" + uuid4().hex
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        response = client.post("/v1/chat/completions", json=wire(sid, stream))
        assert response.status_code == (200 if stream else 500)
        record = app.state.chat_session_store.get(sid)
        assert record.local_memory_source_turns() == frozenset()
        assert record.finish_reason == "error"
        assert '"kind": "local_memory_retrieved"' not in response.text
        replay = client.get(f"/v1/session/{sid}/events")
        assert '"kind": "local_memory_retrieved"' not in replay.text


@pytest.mark.parametrize("outcome", ["completed", "rejected", "aborted"])
def test_sessionless_stream_displays_memory_only_after_provider_acceptance(outcome):
    memory, service = Memory(), Service()
    payload = wire(None)

    async def provider(**kwargs):
        assert memory_text(kwargs["messages"][-1]) == RAW + SUFFIX
        if outcome == "rejected":
            yield {"transport_error": "HTTP 400", "content": "Provider error."}
        elif outcome == "aborted":
            abort_request(payload["request_id"])
            yield {"aborted": True}
        else:
            yield {"content": "Answer."}
            yield {"content": "More."}

    service.chat_stream_async = provider
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app_for(memory)) as client:
        response = client.post("/v1/chat/completions", json=payload)
        assert response.status_code == 200
        assert response.text.count('"kind": "local_memory_retrieved"') == (1 if outcome == "completed" else 0)


def test_stream_prompt_diagnostics_do_not_log_user_or_memory_text(caplog):
    from backend.api.chat import logger

    # The project logger owns its handler; enable propagation for caplog.
    with patch.object(logger, "propagate", True), caplog.at_level("INFO", logger=logger.name):
        with patch("backend.api.chat.get_llm_service", return_value=Service()), TestClient(app_for(Memory())) as client:
            assert client.post("/v1/chat/completions", json=wire(None)).status_code == 200

    assert "role=user" in caplog.text
    assert RAW not in caplog.text
    assert QUOTED not in caplog.text


@pytest.mark.parametrize("stream", [False, True])
def test_registered_bootstrap_prefix_survives_hub_replay_without_display_rows(stream):
    memory, service = Memory(), Service()
    app, sid = app_for(memory), "chat-bootstrap-replay-" + uuid4().hex
    anchor = f"chat:{sid}:bootstrap:imported:user"
    prefix = [{"role": "system", "content": "Pinned system."},
        {"role": "user", "content": "Imported raw.", "metadata": {"chat_message_ref": anchor}},
        {"role": "assistant", "content": "Imported response."}]
    first = {**wire(sid, stream, True, prefix + [{"role": "user", "content": RAW}]), "chat_history_start_ref": anchor}
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        assert client.post("/v1/chat/completions", json=first).status_code == 200
        expected_prefix = deepcopy(service.calls[-1]["messages"])
        replayed = [{"role": "user", "content": RAW, "metadata": {"chat_turn_ref": f"chat:{sid}:1:user"}},
            {"role": "assistant", "content": "Answer.", "metadata": {"chat_message_ref": f"chat:{sid}:1:assistant"}},
            {"role": "user", "content": "Next."}]
        next_request = {**wire(sid, stream, False, replayed), "chat_history_start_ref": anchor}
        response = client.post("/v1/chat/completions", json=next_request)
        assert response.status_code == 200, response.text
        assert service.calls[-1]["messages"][:len(expected_prefix)] == expected_prefix
        assert memory_text(service.calls[-1]["messages"][-1]) == "Next."
        forged = deepcopy(next_request)
        forged["request_id"] = str(uuid4())
        forged["messages"][0]["metadata"] = {"chat_turn_ref": "chat:foreign:1:user"}
        assert client.post("/v1/chat/completions", json=forged).status_code == 409


def test_bootstrap_replay_compact_uses_exact_prefix_then_retires_it():
    memory, service = Memory(), Service()
    app, sid = app_for(memory), "chat-bootstrap-compact-" + uuid4().hex
    anchor = f"chat:{sid}:bootstrap:imported:user"
    prefix = [{"role": "system", "content": "Pinned system."},
        {"role": "user", "content": "Imported raw.", "metadata": {"chat_message_ref": anchor}},
        {"role": "assistant", "content": "Imported response."}]
    captured = []
    class Compact:
        async def run_compact(self, req):
            captured.append(req)
            yield CompactEvent.completed("bootstrap-summary", "Summary.")
    app.state.compact_orchestrator = Compact()
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        first = {**wire(sid, True, True, prefix + [{"role": "user", "content": RAW}]), "chat_history_start_ref": anchor}
        assert client.post("/v1/chat/completions", json=first).status_code == 200
        source = [{"role": "user", "content": RAW, "metadata": {"chat_turn_ref": f"chat:{sid}:1:user"}},
            {"role": "assistant", "content": "Answer.", "metadata": {"chat_message_ref": f"chat:{sid}:1:assistant"}}]
        compact = client.post("/v1/compact/run", json={"mode": "chat", "session_id": sid,
            "messages": source, "chat_history_start_ref": anchor})
        assert compact.status_code == 200, compact.text
        assert [message.content for message in captured[0].cache_first_body_messages] == [
            "Pinned system.", "Imported raw.", "Imported response.", service.calls[0]["messages"][-1].content, "Answer."]
        missing = wire(sid, True, False, source + [{"role": "user", "content": "Next."}])
        assert client.post("/v1/chat/completions", json=missing).status_code == 409
        replaced = wire(sid, True, False, [{"role": "system", "content": "Summary.",
            "metadata": {"compact_summary": True, "summary_id": "bootstrap-summary"}},
            {"role": "user", "content": "Next."}])
        response = client.post("/v1/chat/completions", json=replaced)
        assert response.status_code == 200, response.text
        record = app.state.chat_session_store.get(sid)
        assert not record.local_memory_bootstrap_snapshot()
        assert not any("Imported" in str(message.content) or SUFFIX in str(message.content)
            for message in service.calls[-1]["messages"])
        resurrect = {**wire(sid, True, False, source + [{"role": "user", "content": "Return old?"}]),
            "chat_history_start_ref": anchor}
        assert client.post("/v1/chat/completions", json=resurrect).status_code == 409


def test_typed_sync_transport_error_does_not_commit_chat_tail():
    memory, service = Memory(), Service()
    async def rejected(**kwargs):
        return GenerationResult(text="error display", transport_error="upstream rejected")
    service.chat_async = rejected
    app, sid = app_for(memory), "chat-typed-error-" + uuid4().hex
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        assert client.post("/v1/chat/completions", json=wire(sid, False)).status_code == 500
        record = app.state.chat_session_store.get(sid)
        assert not record.local_memory_source_turns()
        assert record.finish_reason == "error"


def test_auto_compact_retires_bootstrap_projection_before_new_tail_commit():
    memory, service = Memory(), Service()
    app, sid = app_for(memory), "chat-bootstrap-auto-" + uuid4().hex
    anchor = f"chat:{sid}:bootstrap:imported:user"
    prefix = [{"role": "system", "content": "Pinned system."},
        {"role": "user", "content": "Imported.", "metadata": {"chat_message_ref": anchor}}]
    class Compact:
        async def run_compact(self, req):
            yield CompactEvent.completed("bootstrap-auto-summary", "Summary.")
    app.state.compact_orchestrator = Compact()
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        first = {**wire(sid, True, True, prefix + [{"role": "user", "content": RAW}]), "chat_history_start_ref": anchor}
        assert client.post("/v1/chat/completions", json=first).status_code == 200
        later = prefix + [{"role": "user", "content": RAW, "metadata": {"chat_turn_ref": f"chat:{sid}:1:user"}},
            {"role": "assistant", "content": "Answer."}, {"role": "user", "content": "New question."}]
        next_request = {**wire(sid, True, True, later), "chat_history_start_ref": anchor}
        with patch("backend.api.chat._should_auto_compact_chat", return_value=True):
            response = client.post("/v1/chat/completions", json=next_request)
        assert response.status_code == 200, response.text
        record = app.state.chat_session_store.get(sid)
        assert not record.local_memory_bootstrap_snapshot()
        assert record.local_memory_source_turns() == frozenset({2})
        after_compact = service.calls[-1]["messages"]
        assert [message.role for message in after_compact] == ["system", "user", "user"]
        assert after_compact[0].content == "Pinned system."
        assert memory_text(after_compact[-1]) == "New question." + SUFFIX
        assert f'chat:{sid}:2:user' in response.text
        summary = {"role": "system", "content": "Summary.",
            "metadata": {"compact_summary": True, "summary_id": "bootstrap-auto-summary"}}
        following = wire(sid, True, False, [prefix[0], summary,
            {"role": "user", "content": "New question.", "metadata": {"chat_turn_ref": f"chat:{sid}:2:user"}},
            {"role": "assistant", "content": "Answer."}, {"role": "user", "content": "Next."}])
        assert client.post("/v1/chat/completions", json=following).status_code == 200
        assert service.calls[-1]["messages"][:len(after_compact)] == after_compact


def test_auto_compact_registration_failure_rolls_back_summary_before_streaming_new_turn():
    memory, service = Memory(), Service()
    app, sid = app_for(memory), "chat-auto-registration-failure-" + uuid4().hex
    summary_id = "abandoned-auto-summary"

    class Compact:
        async def run_compact(self, req):
            yield CompactEvent.started(summary_id, "auto", "chat")
            yield CompactEvent.completed(summary_id, "Summary.")

    app.state.compact_orchestrator = Compact()
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        first = wire(sid)
        assert client.post("/v1/chat/completions", json=first).status_code == 200
        record = app.state.chat_session_store.get(sid)
        anchor = f"chat:{sid}:1:user"
        later = [first["messages"][0],
            {"role": "user", "content": RAW, "metadata": {"chat_turn_ref": anchor}},
            {"role": "assistant", "content": "Answer."}, {"role": "user", "content": "Next."}]
        payload = {**wire(sid, True, True, later), "chat_history_start_ref": anchor}
        with (
            patch("backend.api.chat._should_auto_compact_chat", return_value=True),
            patch.object(record, "register_local_memory_compaction", return_value=False),
        ):
            response = client.post("/v1/chat/completions", json=payload)
        assert response.status_code == 200
        assert '"kind": "compact_completed"' not in response.text
        assert '"kind": "compact_failed"' in response.text
        assert summary_id in response.text
        assert [memory_text(message) for message in service.calls[-1]["messages"]] == [
            "Stable system.", RAW + SUFFIX, "Answer.", "Next." + SUFFIX,
        ]
        assert record.local_memory_source_turns() == frozenset({1, 2})


@pytest.mark.parametrize("outcome", ["rejected", "stopped", "no_match", "unavailable", "off"])
def test_admitted_bootstrap_is_replayable_without_committing_failed_or_empty_memory(outcome):
    memory, service = Memory(), Service()
    app, sid = app_for(memory), "chat-bootstrap-admission-" + uuid4().hex
    anchor = f"chat:{sid}:bootstrap:imported:user"
    prefix = [{"role": "user", "content": "Imported.", "metadata": {"chat_message_ref": anchor}}]
    if outcome == "rejected":
        async def rejected(**kwargs):
            yield {"transport_error": "HTTP400", "content": "error"}
        service.chat_stream_async = rejected
    elif outcome == "stopped":
        async def stopped(raw, **kwargs):
            if not kwargs["enabled"]:
                return PreparedUserTurn(raw, raw, "disabled")
            abort_request(first["request_id"])
            return PreparedUserTurn(raw, raw + SUFFIX, "matched", memory_texts=(QUOTED,))
        memory.prepare_user_turn = stopped
    elif outcome == "no_match":
        async def no_match(raw, **kwargs):
            return PreparedUserTurn(raw, raw, "no_match")
        memory.prepare_user_turn = no_match
    elif outcome == "unavailable":
        app.state.local_memory_service = None
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        first = {**wire(sid, True, outcome != "off", prefix + [{"role": "user", "content": RAW}]),
            "chat_history_start_ref": anchor}
        assert client.post("/v1/chat/completions", json=first).status_code == 200
        record = app.state.chat_session_store.get(sid)
        assert not record.local_memory_source_turns()
        async def accepted(**kwargs):
            service.calls.append(deepcopy(kwargs))
            yield {"content": "Answer."}
        service.chat_stream_async = accepted
        replayed = [{"role": "user", "content": RAW, "metadata": {"chat_turn_ref": f"chat:{sid}:1:user"}},
            {"role": "assistant", "content": ""}, {"role": "user", "content": "Next."}]
        response = client.post("/v1/chat/completions", json={**wire(sid, True, False, replayed),
            "chat_history_start_ref": anchor})
        assert response.status_code == 200, response.text
        assert service.calls[-1]["messages"][0].content == "Imported."
        assert memory_text(service.calls[-1]["messages"][1]) == RAW
        assert not record.local_memory_source_turns()


@pytest.mark.parametrize("stream", [False, True])
def test_chat_clear_historical_memories_clears_prior_turn_and_keeps_followups_and_compact_valid(stream):
    suffixes = {
        "Turn one.": '\n\n[Local memory reference]\n{"text":"mem-1"}\n[End of local memory reference]',
        "Turn two.": '\n\n[Local memory reference]\n{"text":"mem-2"}\n[End of local memory reference]',
    }

    class ClearableMemory:
        config = SimpleNamespace(enabled=True, retrieval=SimpleNamespace(clear_historical_memories=True))

        def __init__(self):
            self.calls = []

        async def prepare_user_turn(self, raw, *, enabled, **kwargs):
            self.calls.append((raw, enabled))
            if not enabled:
                return PreparedUserTurn(raw, raw, "disabled")
            suffix = suffixes.get(raw, "")
            if suffix:
                return PreparedUserTurn(raw, raw + suffix, "matched", memory_texts=(f"quoted-{raw}",))
            return PreparedUserTurn(raw, raw, "no_match")

    memory, service = ClearableMemory(), Service()
    app, sid = app_for(memory), "chat-clear-history-" + uuid4().hex
    compact_captured = []

    class Compact:
        async def run_compact(self, req):
            compact_captured.append(req)
            yield CompactEvent.completed("summary-cleared", "Summary.")

    app.state.compact_orchestrator = Compact()
    anchor = f"chat:{sid}:1:user"

    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        t1 = wire(sid, stream, True, [
            {"role": "system", "content": "Stable system."},
            {"role": "user", "content": "Turn one."},
        ])
        assert client.post("/v1/chat/completions", json=t1).status_code == 200
        assert memory_text(service.calls[-1]["messages"][-1]) == "Turn one." + suffixes["Turn one."]

        t2 = {
            **wire(sid, stream, True, [
                {"role": "system", "content": "Stable system."},
                {"role": "user", "content": "Turn one.", "metadata": {"chat_turn_ref": f"chat:{sid}:1:user"}},
                {"role": "assistant", "content": "Answer."},
                {"role": "user", "content": "Turn two."},
            ]),
            "chat_history_start_ref": anchor,
        }
        assert client.post("/v1/chat/completions", json=t2).status_code == 200
        assert [memory_text(m) for m in service.calls[-1]["messages"]] == [
            "Stable system.",
            "Turn one.",
            "Answer.",
            "Turn two." + suffixes["Turn two."],
        ]
        record = app.state.chat_session_store.get(sid)
        assert record.local_memory_source_turns() == frozenset({2})
        assert service.calls[1]["messages"][1].content == service.calls[0]["messages"][-1].content.replace(
            suffixes["Turn one."], ""
        )
        replay = client.get(f"/v1/session/{sid}/events")
        assert replay.status_code == 200
        assert replay.text.count('"kind": "local_memory_retrieved"') == 2

        # Turn 3 with local memory OFF must accept Turn 1's chat_turn_ref without 409 and keep Turn 1 cleared.
        t3 = {
            **wire(sid, stream, False, [
                {"role": "system", "content": "Stable system."},
                {"role": "user", "content": "Turn one.", "metadata": {"chat_turn_ref": f"chat:{sid}:1:user"}},
                {"role": "assistant", "content": "Answer."},
                {"role": "user", "content": "Turn two.", "metadata": {"chat_turn_ref": f"chat:{sid}:2:user"}},
                {"role": "assistant", "content": "Answer."},
                {"role": "user", "content": "Turn three."},
            ]),
            "chat_history_start_ref": anchor,
        }
        res_t3 = client.post("/v1/chat/completions", json=t3)
        assert res_t3.status_code == 200, res_t3.text
        assert [memory_text(m) for m in service.calls[-1]["messages"]] == [
            "Stable system.",
            "Turn one.",
            "Answer.",
            "Turn two." + suffixes["Turn two."],
            "Answer.",
            "Turn three.",
        ]

        compact = client.post("/v1/compact/run", json={
            "mode": "chat",
            "session_id": sid,
            "chat_history_start_ref": anchor,
            "messages": [
                {"role": "system", "content": "Stable system."},
                {"role": "user", "content": "Turn one.", "metadata": {"chat_turn_ref": f"chat:{sid}:1:user"}},
                {"role": "assistant", "content": "Answer."},
                {"role": "user", "content": "Turn two.", "metadata": {"chat_turn_ref": f"chat:{sid}:2:user"}},
                {"role": "assistant", "content": "Answer."},
            ],
        })
        assert compact.status_code == 200, compact.text
        assert compact_captured[0].body_messages == service.calls[-1]["messages"][:-1]
        assert [memory_text(m) for m in compact_captured[0].body_messages] == [
            "Stable system.",
            "Turn one.",
            "Answer.",
            "Turn two." + suffixes["Turn two."],
            "Answer.",
        ]


@pytest.mark.parametrize("stream", [False, True])
def test_chat_clear_historical_memories_no_match_clears_and_failure_preserves(stream):
    class ClearableMemory:
        config = SimpleNamespace(enabled=True, retrieval=SimpleNamespace(clear_historical_memories=True))

        async def prepare_user_turn(self, raw, *, enabled, **kwargs):
            if not enabled:
                return PreparedUserTurn(raw, raw, "disabled")
            if raw == "Turn one.":
                return PreparedUserTurn(raw, raw + SUFFIX, "matched", memory_texts=(QUOTED,))
            return PreparedUserTurn(raw, raw, "no_match")

    memory, service = ClearableMemory(), Service()
    app, sid = app_for(memory), "chat-clear-nomatch-" + uuid4().hex
    anchor = f"chat:{sid}:1:user"
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        assert client.post("/v1/chat/completions", json=wire(sid, stream, True, [
            {"role": "system", "content": "Stable system."},
            {"role": "user", "content": "Turn one."},
        ])).status_code == 200
        record = app.state.chat_session_store.get(sid)
        assert record.local_memory_source_turns() == frozenset({1})

        orig_stream, orig_sync = service.chat_stream_async, service.chat_async

        async def fail_stream(**kwargs):
            raise RuntimeError("provider rejected")
            yield {}

        async def fail_sync(**kwargs):
            raise RuntimeError("provider rejected")

        service.chat_stream_async, service.chat_async = fail_stream, fail_sync
        failed = {
            **wire(sid, stream, True, [
                {"role": "system", "content": "Stable system."},
                {"role": "user", "content": "Turn one.", "metadata": {"chat_turn_ref": f"chat:{sid}:1:user"}},
                {"role": "assistant", "content": "Answer."},
                {"role": "user", "content": "Turn two."},
            ]),
            "chat_history_start_ref": anchor,
        }
        client.post("/v1/chat/completions", json=failed)
        # Pre-acceptance rejection must keep Turn 1's memory intact.
        assert record.local_memory_source_turns() == frozenset({1})

        service.chat_stream_async, service.chat_async = orig_stream, orig_sync
        succeeded = {
            **wire(sid, stream, True, [
                {"role": "system", "content": "Stable system."},
                {"role": "user", "content": "Turn one.", "metadata": {"chat_turn_ref": f"chat:{sid}:1:user"}},
                {"role": "assistant", "content": "Answer."},
                {"role": "user", "content": "Turn two."},
            ]),
            "chat_history_start_ref": anchor,
        }
        assert client.post("/v1/chat/completions", json=succeeded).status_code == 200
        assert [memory_text(m) for m in service.calls[-1]["messages"]] == [
            "Stable system.",
            "Turn one.",
            "Answer.",
            "Turn two.",
        ]
        assert record.local_memory_source_turns() == frozenset()
        replay = client.get(f"/v1/session/{sid}/events")
        assert replay.text.count('"kind": "local_memory_retrieved"') == 1


def test_chat_clear_historical_memories_default_false_preserves_prior_turn():
    memory, service = Memory(), Service()
    memory.config = SimpleNamespace(enabled=True, retrieval=SimpleNamespace(clear_historical_memories=False))
    app, sid = app_for(memory), "chat-keep-history-" + uuid4().hex
    anchor = f"chat:{sid}:1:user"
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        assert client.post("/v1/chat/completions", json=wire(sid, True, True)).status_code == 200
        second = {
            **wire(sid, True, True, [
                {"role": "system", "content": "Stable system."},
                {"role": "user", "content": RAW, "metadata": {"chat_turn_ref": f"chat:{sid}:1:user"}},
                {"role": "assistant", "content": "Answer."},
                {"role": "user", "content": "Second."},
            ]),
            "chat_history_start_ref": anchor,
        }
        assert client.post("/v1/chat/completions", json=second).status_code == 200
        assert [memory_text(m) for m in service.calls[-1]["messages"]] == [
            "Stable system.",
            RAW + SUFFIX,
            "Answer.",
            "Second." + SUFFIX,
        ]
        assert app.state.chat_session_store.get(sid).local_memory_source_turns() == frozenset({1, 2})


@pytest.mark.parametrize("stream", [False, True])
def test_receipt_without_memory_is_frozen_per_admitted_turn_and_truncatable(stream):
    service = Service()
    app, sid = app_for(None), "chat-receipt-" + uuid4().hex
    stamp = "2026-12-12T09:41:03.182740-08:00"
    supplied = "[Turn context]\nThis text is mine.\n[/Turn context]"
    first = wire(sid, stream, False, [{"role": "user", "content": supplied}])
    with (
        patch("backend.api.chat.get_llm_service", return_value=service),
        patch("backend.api.chat.capture_receipt", return_value=datetime.fromisoformat(stamp)),
        TestClient(app) as client,
    ):
        assert client.post("/v1/chat/completions", json=first).status_code == 200
        assert client.post("/v1/chat/completions", json=first).status_code == 200
        assert len(service.calls) == 1
        one = service.calls[0]["messages"][0].content
        assert one.startswith(supplied + "\n\n[Turn context]\n")
        assert stamp in one and "final_answer" not in one
        history = [{"role": "user", "content": supplied, "metadata": {"chat_turn_ref": f"chat:{sid}:1:user"}},
                   {"role": "assistant", "content": "Answer."}, *first["messages"]]
        assert client.post("/v1/chat/completions", json=wire(sid, stream, False, history)).status_code == 200
        sent = service.calls[-1]["messages"]
        assert sent[0].content == one
        two = sent[-1].content
        assert two.startswith(supplied) and stamp in two and two != one
        assert "receipt 2" in two
        history[0]["metadata"]["chat_turn_ref"] = f"chat:{sid}:2:user"
        assert client.post("/v1/chat/completions", json=wire(sid, stream, False, history)).status_code == 200
        assert service.calls[-1]["messages"][0].content == two
        assert stamp not in client.get(f"/v1/session/{sid}/events").text
        history[0]["content"] = "tampered"
        assert client.post("/v1/chat/completions", json=wire(sid, stream, False, history)).status_code == 409
        history[0]["metadata"]["chat_turn_ref"] = "chat:foreign:1:user"
        assert client.post("/v1/chat/completions", json=wire(sid, stream, False, history)).status_code == 409


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/responses"])
@pytest.mark.parametrize("stream", [False, True])
def test_stateless_chat_only_stamps_real_new_user_message(path, stream):
    service = Service()
    history = [{"role": "user", "content": "old"}, {"role": "assistant", "content": "answer"}]
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app_for(None)) as client:
        for role in ("user", "assistant", "tool"):
            payload = wire(None, stream, False, history + [{"role": role, "content": "latest"}])
            response = client.post(path, json=payload)
            assert response.status_code == 200, response.text
            sent = service.calls[-1]["messages"]
            assert sent[0].content == "old"
            if role == "user":
                assert sent[-1].content.startswith("latest\n\n[Turn context]\n")
            else:
                assert sent[-1].content == "latest"
            assert "[Turn context]" not in response.text


@pytest.mark.parametrize("stream", [True, False])
def test_receipt_precedes_model_initialization_and_stays_out_of_retrieval(stream, monkeypatch):
    memory, service = Memory(), Service()
    service.is_ready = False
    original = datetime.fromisoformat("2026-12-12T01:02:03.456789-08:00")
    later = datetime.fromisoformat("2026-12-12T01:12:03.456789-08:00")
    monkeypatch.setattr("backend.api.chat.capture_receipt", lambda: original)

    def initialize():
        monkeypatch.setattr("backend.api.chat.capture_receipt", lambda: later)
        return True

    service.initialize = initialize
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app_for(memory)) as client:
        payload = wire("chat-initialization-" + uuid4().hex, stream)
        assert client.post("/v1/chat/completions", json=payload).status_code == 200
        sent = service.calls[-1]["messages"][-1]
        assert memory.calls[0][0] == RAW
        assert memory_text(sent) == RAW + SUFFIX
        assert original.isoformat() in sent.content


def test_chat_compact_retires_only_referenced_receipts_without_local_memory():
    service = Service()
    app, sid = app_for(None), "chat-receipt-compact-" + uuid4().hex
    captured = []

    class Compact:
        async def run_compact(self, request):
            captured.append(request)
            yield CompactEvent.completed("compact-2", "Summary.")

    app.state.compact_orchestrator = Compact()
    with patch("backend.api.chat.get_llm_service", return_value=service), TestClient(app) as client:
        for _ in range(2):
            assert client.post("/v1/chat/completions", json=wire(sid, False, False)).status_code == 200
        historical = {"role": "user", "content": RAW, "metadata": {"chat_turn_ref": f"chat:{sid}:2:user"}}
        compact = client.post("/v1/compact/run", json={"mode": "chat", "session_id": sid,
            "messages": [historical, {"role": "assistant", "content": "Answer."}]})
        assert compact.status_code == 200, compact.text
        assert captured[0].body_messages[0] == service.calls[1]["messages"][-1]
        summary = {"role": "system", "content": "Summary.", "metadata": {
            "compact_summary": True, "summary_id": "compact-2"}}
        current = {"role": "user", "content": "Next."}
        assert client.post("/v1/chat/completions", json=wire(sid, False, False, [summary, current])).status_code == 200
        assert "[Turn context]" not in service.calls[-1]["messages"][0].content
        assert client.post("/v1/chat/completions", json=wire(sid, False, False, [historical, current])).status_code == 409
        historical["metadata"]["chat_turn_ref"] = f"chat:{sid}:1:user"
        assert client.post("/v1/chat/completions", json=wire(sid, False, False, [historical, current])).status_code == 200
        assert service.calls[-1]["messages"][0] == service.calls[0]["messages"][-1]
