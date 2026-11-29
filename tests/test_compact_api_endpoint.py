"""Smoke tests for POST /v1/compact/run endpoint."""
import json
import pytest

pytestmark = pytest.mark.asyncio(loop_scope="function")

from httpx import ASGITransport, AsyncClient

from backend.compact.orchestrator import CompactOrchestrator


class _StubLLM:
    async def chat_stream_async(self, **kwargs):
        for c in ["<analysis>think</analysis><summary>Test summary</summary>"]:
            yield {"content": c}


def _patch_compact_orchestrator(monkeypatch):
    """Inject a stubbed orchestrator into app.state for endpoint tests."""
    from backend.main import app
    from backend.config import get_config, CompactConfig, CompactionPromptsConfig

    cfg = get_config()
    monkeypatch.setattr(cfg.compact, "validation_min_summary_chars", 1)
    monkeypatch.setattr(cfg.compact, "validation_min_summary_prompt_ratio", 0.0)
    monkeypatch.setattr(cfg.compact, "validation_require_summary_sections", False)
    monkeypatch.setattr(app.state, "compact_orchestrator", CompactOrchestrator(
        llm_service=_StubLLM(),
        config=cfg.compact,
        prompts=cfg.agent_prompts.compaction,
    ), raising=False)


@pytest.mark.asyncio
async def test_compact_run_chat_mode_streams_started_completed(monkeypatch, access_security):
    _patch_compact_orchestrator(monkeypatch)
    from backend.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url=access_security.base_url, headers=access_security.headers) as client:
        body = {
            "mode": "chat",
            # v2 builder requires body_messages[0].role == "system" (spec §5.2).
            "messages": [
                {"role": "system", "content": "You are a session history compressor."},
                {"role": "user", "content": "old conversation"},
            ],
        }
        text = ""
        async with client.stream("POST", "/v1/compact/run", json=body) as resp:
            assert resp.status_code == 200
            async for chunk in resp.aiter_text():
                text += chunk
                if "compact_completed" in text or "compact_failed" in text:
                    break
    # Parse SSE lines to verify event sequence
    events = []
    for line in text.split("\n"):
        line = line.strip()
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload and payload != "[DONE]":
                events.append(json.loads(payload))
    assert events, "expected at least one compact event"
    assert events[0]["kind"] == "compact_started"
    assert events[-1]["kind"] == "compact_completed"
    assert "Test summary" in events[-1]["text"]


@pytest.mark.asyncio
async def test_compact_run_chat_mode_handles_missing_system_message(monkeypatch, access_security):
    """Chat manual compact tolerates callers that omit a system message.

    The reliable compact path inserts the compact-specific system prompt and
    preserves the user history tail.
    """
    _patch_compact_orchestrator(monkeypatch)
    from backend.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url=access_security.base_url, headers=access_security.headers) as client:
        body = {
            "mode": "chat",
            "messages": [{"role": "user", "content": "no system here"}],
        }
        text = ""
        async with client.stream("POST", "/v1/compact/run", json=body) as resp:
            assert resp.status_code == 200
            async for chunk in resp.aiter_text():
                text += chunk
                if "compact_completed" in text or "compact_failed" in text or "[DONE]" in text:
                    break
    assert "compact_completed" in text
    assert "compact_failed" not in text


@pytest.mark.asyncio
async def test_compact_run_with_custom_instructions(monkeypatch, access_security):
    _patch_compact_orchestrator(monkeypatch)
    from backend.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url=access_security.base_url, headers=access_security.headers) as client:
        body = {
            "mode": "chat",
            "messages": [
                {"role": "system", "content": "You are a session history compressor."},
                {"role": "user", "content": "x"},
            ],
            "custom_instructions": "focus on code",
        }
        text = ""
        async with client.stream("POST", "/v1/compact/run", json=body) as client_resp:
            async for chunk in client_resp.aiter_text():
                text += chunk
                if "[DONE]" in text:
                    break
    assert "compact_completed" in text


@pytest.mark.asyncio
async def test_compact_run_chat_mode_consumes_compact_metadata_before_body_messages(monkeypatch, access_security):
    from backend.main import app
    from backend.compact.types import CompactEvent

    captured = {}

    class _CapturingOrchestrator:
        async def run_compact(self, req):
            captured["body_messages"] = req.body_messages
            yield CompactEvent.started("sid", req.trigger, req.mode)
            yield CompactEvent.completed("sid", "summary")

    monkeypatch.setattr(app.state, "compact_orchestrator", _CapturingOrchestrator(), raising=False)

    async with AsyncClient(transport=ASGITransport(app=app), base_url=access_security.base_url, headers=access_security.headers) as client:
        body = {
            "mode": "chat",
            "messages": [
                {"role": "system", "content": "SYS"},
                {"role": "user", "content": "old", "metadata": {"pre_compact": True}},
                {
                    "role": "assistant",
                    "content": "prior summary",
                    "metadata": {"compact_summary": True, "summary_id": "compact-1"},
                },
                {"role": "user", "content": "new"},
            ],
        }
        text = ""
        async with client.stream("POST", "/v1/compact/run", json=body) as resp:
            assert resp.status_code == 200
            async for chunk in resp.aiter_text():
                text += chunk
                if "[DONE]" in text:
                    break

    assert "compact_completed" in text
    contents = [m.content for m in captured["body_messages"]]
    assert all(content != "old" for content in contents)
    assert contents[0] == "SYS"
    assert contents[1] != "prior summary"
    assert "prior summary" in contents[1]
    assert contents[-1] == "new"


@pytest.mark.asyncio
async def test_compact_run_chat_mode_preserves_system_runtime_before_latest_compact_summary(monkeypatch, access_security):
    from backend.main import app
    from backend.config import get_config
    from backend.compact.types import CompactEvent

    cfg = get_config()
    monkeypatch.setattr(cfg.compact, "prompt_shape", "cache_first_tail_with_fallback")
    monkeypatch.setattr(cfg.compact, "prompt_control_enabled", True)

    captured = {}

    class _CapturingOrchestrator:
        async def run_compact(self, req):
            captured["req"] = req
            yield CompactEvent.started("sid", req.trigger, req.mode)
            yield CompactEvent.completed("sid", "summary")

    monkeypatch.setattr(app.state, "compact_orchestrator", _CapturingOrchestrator(), raising=False)

    async with AsyncClient(transport=ASGITransport(app=app), base_url=access_security.base_url, headers=access_security.headers) as client:
        body = {
            "mode": "chat",
            "messages": [
                {"role": "system", "content": "SYSTEM NOW"},
                {"role": "system", "content": "RUNTIME NOW"},
                {"role": "user", "content": "old", "metadata": {"pre_compact": True}},
                {
                    "role": "assistant",
                    "content": "prior summary",
                    "metadata": {"compact_summary": True, "summary_id": "compact-1"},
                },
                {"role": "user", "content": "new"},
            ],
        }
        text = ""
        async with client.stream("POST", "/v1/compact/run", json=body) as resp:
            assert resp.status_code == 200
            async for chunk in resp.aiter_text():
                text += chunk
                if "[DONE]" in text:
                    break

    assert "compact_completed" in text
    req = captured["req"]
    assert [m.content for m in req.body_messages[:2]] == ["SYSTEM NOW", "RUNTIME NOW"]
    assert [m.content for m in req.cache_first_body_messages[:2]] == [
        "SYSTEM NOW",
        "RUNTIME NOW",
    ]
    assert "prior summary" in req.cache_first_body_messages[2].content
    assert req.cache_first_body_messages[-1].content == "new"


@pytest.mark.asyncio
async def test_compact_run_chat_mode_builds_cache_first_source_when_prompt_control_enabled(monkeypatch, access_security):
    from backend.main import app
    from backend.config import get_config
    from backend.compact.types import CompactEvent

    cfg = get_config()
    monkeypatch.setattr(cfg.compact, "prompt_shape", "cache_first_tail_with_fallback")
    monkeypatch.setattr(cfg.compact, "prompt_control_enabled", True)
    monkeypatch.setattr(
        cfg.agent_prompts.compaction,
        "compact_control_user_instruction",
        "[[SENTINEL]] summarize prior messages.",
    )

    captured = {}

    class _CapturingOrchestrator:
        async def run_compact(self, req):
            captured["req"] = req
            yield CompactEvent.started("sid", req.trigger, req.mode)
            yield CompactEvent.completed("sid", "summary")

    monkeypatch.setattr(app.state, "compact_orchestrator", _CapturingOrchestrator(), raising=False)

    async with AsyncClient(transport=ASGITransport(app=app), base_url=access_security.base_url, headers=access_security.headers) as client:
        body = {
            "mode": "chat",
            "messages": [
                {"role": "system", "content": "NORMAL CHAT SYSTEM"},
                {"role": "user", "content": "first question"},
                {"role": "assistant", "content": "first answer"},
                {"role": "user", "content": "[[SENTINEL]] literal user text"},
            ],
        }
        text = ""
        async with client.stream("POST", "/v1/compact/run", json=body) as resp:
            assert resp.status_code == 200
            async for chunk in resp.aiter_text():
                text += chunk
                if "[DONE]" in text:
                    break

    assert "compact_completed" in text
    req = captured["req"]
    assert req.body_messages is not None
    assert req.cache_first_body_messages is not None
    assert req.reference_messages == req.cache_first_body_messages
    assert [m.role for m in req.cache_first_body_messages] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert req.cache_first_body_messages[0].content.startswith("NORMAL CHAT SYSTEM")
    assert "If latest user starts with [[SENTINEL]], compact." not in req.cache_first_body_messages[0].content
    assert "INTERNAL COMPACT CONTROL RULE" not in req.cache_first_body_messages[0].content
    assert req.cache_first_body_messages[1].content == "first question"
    assert req.cache_first_body_messages[2].content == "first answer"
    assert req.cache_first_body_messages[3].content == "[[SENTINEL]] literal user text"


@pytest.mark.asyncio
async def test_compact_run_chat_mode_stays_reliable_only_when_prompt_control_disabled(monkeypatch, access_security):
    from backend.main import app
    from backend.config import get_config
    from backend.compact.types import CompactEvent

    cfg = get_config()
    monkeypatch.setattr(cfg.compact, "prompt_shape", "cache_first_tail_with_fallback")
    monkeypatch.setattr(cfg.compact, "prompt_control_enabled", False)

    captured = {}

    class _CapturingOrchestrator:
        async def run_compact(self, req):
            captured["req"] = req
            yield CompactEvent.started("sid", req.trigger, req.mode)
            yield CompactEvent.completed("sid", "summary")

    monkeypatch.setattr(app.state, "compact_orchestrator", _CapturingOrchestrator(), raising=False)

    async with AsyncClient(transport=ASGITransport(app=app), base_url=access_security.base_url, headers=access_security.headers) as client:
        body = {
            "mode": "chat",
            "messages": [{"role": "user", "content": "hello"}],
        }
        text = ""
        async with client.stream("POST", "/v1/compact/run", json=body) as resp:
            assert resp.status_code == 200
            async for chunk in resp.aiter_text():
                text += chunk
                if "[DONE]" in text:
                    break

    assert "compact_completed" in text
    req = captured["req"]
    assert req.body_messages is not None
    assert req.cache_first_body_messages is None
    assert req.reference_messages is None
    assert [(m.role, m.content) for m in req.body_messages] == [("user", "hello")]


@pytest.mark.asyncio
async def test_compact_run_returns_503_when_orchestrator_unavailable(monkeypatch, access_security):
    from backend.main import app

    monkeypatch.setattr(app.state, "compact_orchestrator", None, raising=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=access_security.base_url, headers=access_security.headers) as client:
        body = {
            "mode": "chat",
            "messages": [
                {"role": "system", "content": "SYS"},
                {"role": "user", "content": "x"},
            ],
        }
        text = ""
        async with client.stream("POST", "/v1/compact/run", json=body) as resp:
            assert resp.status_code == 503
            async for chunk in resp.aiter_text():
                text += chunk
                if "[DONE]" in text:
                    break
    assert "service_unavailable" in text
    assert resp.headers.get("cache-control") == "no-cache, no-transform"
    assert resp.headers.get("x-accel-buffering") == "no"


@pytest.mark.asyncio
async def test_compact_run_chat_mode_sets_sse_headers_and_prepares_multimodal_images(
    monkeypatch, access_security
):
    import base64
    import io
    from PIL import Image
    from backend.main import app
    from backend.config import get_config
    from backend.compact.types import CompactEvent

    cfg = get_config()
    monkeypatch.setattr(cfg.model, "max_image_dimension", 8)
    monkeypatch.setattr(cfg.compact, "prompt_shape", "cache_first_tail_with_fallback")
    monkeypatch.setattr(cfg.compact, "prompt_control_enabled", True)

    image = Image.new("RGB", (16, 16), "green")
    buf = io.BytesIO()
    image.save(buf, format="JPEG")
    original_url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()

    captured = {}

    class _CapturingOrchestrator:
        async def run_compact(self, req):
            captured["req"] = req
            yield CompactEvent.started("compact-img-1", req.trigger, req.mode)
            yield CompactEvent.completed("compact-img-1", "Summary with image")

    monkeypatch.setattr(app.state, "compact_orchestrator", _CapturingOrchestrator(), raising=False)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=access_security.base_url,
        headers=access_security.headers,
    ) as client:
        body = {
            "mode": "chat",
            "messages": [
                {"role": "system", "content": "SYS"},
                {
                    "role": "user",
                    "content": [{"type": "image_url", "image_url": {"url": original_url}}],
                },
            ],
        }
        async with client.stream("POST", "/v1/compact/run", json=body) as resp:
            assert resp.status_code == 200
            assert resp.headers.get("cache-control") == "no-cache, no-transform"
            assert resp.headers.get("x-accel-buffering") == "no"
            text = ""
            async for chunk in resp.aiter_text():
                text += chunk
                if "[DONE]" in text:
                    break

    assert "compact_completed" in text
    prepared_url = captured["req"].cache_first_body_messages[1].content[0]["image_url"]["url"]
    assert prepared_url != original_url
    with Image.open(io.BytesIO(base64.b64decode(prepared_url.split(",", 1)[1]))) as resized:
        assert resized.size == (8, 8)


@pytest.mark.asyncio
async def test_compact_run_chat_mode_persists_boundary_to_hub_for_restore_and_enforces_concurrency(
    monkeypatch, access_security
):
    import asyncio
    from backend.main import app
    from backend.api.chat_session_store import ChatSessionStore
    from backend.compact.types import CompactEvent
    from backend.session_hub_runtime import SessionHubRuntime, subscribe_session_hub

    runtime = SessionHubRuntime()
    store = ChatSessionStore()
    monkeypatch.setattr(app.state, "session_hub_runtime", runtime, raising=False)
    monkeypatch.setattr(app.state, "chat_session_store", store, raising=False)

    sid = "chat-manual-compact-restore"
    record = store.get_or_create(sid, runtime=runtime)

    # 1. Busy session (active producer) must be rejected with session_busy.
    active_token = record.hub.claim_producer()
    assert active_token is not None
    _patch_compact_orchestrator(monkeypatch)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=access_security.base_url,
        headers=access_security.headers,
    ) as client:
        busy_resp = await client.post(
            "/v1/compact/run",
            json={
                "mode": "chat",
                "session_id": sid,
                "messages": [
                    {"role": "system", "content": "SYS"},
                    {"role": "user", "content": "turn 1"},
                ],
            },
        )
        assert busy_resp.status_code == 200
        assert '"reason": "session_busy"' in busy_resp.text
    record.hub.close("completed", producer_token=active_token)
    record.hub.release_producer(active_token)

    # 2. While manual compact is in flight, a second concurrent manual compact is rejected,
    #    and after completion Hub contains compact_started + compact_completed for Restore!
    entered = asyncio.Event()
    release = asyncio.Event()

    class _GatedOrchestrator:
        async def run_compact(self, req):
            yield CompactEvent.started("compact-restore-1", req.trigger, req.mode)
            entered.set()
            await release.wait()
            yield CompactEvent.completed(
                "compact-restore-1",
                "Summary:\nRestorable manual summary.",
                metadata={"trigger": "manual", "mode": "chat"},
            )

    monkeypatch.setattr(app.state, "compact_orchestrator", _GatedOrchestrator(), raising=False)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=access_security.base_url,
        headers=access_security.headers,
    ) as client:
        body = {
            "mode": "chat",
            "session_id": sid,
            "messages": [
                {"role": "system", "content": "SYS"},
                {"role": "user", "content": "turn 1"},
                {"role": "assistant", "content": "reply 1"},
            ],
        }
        first_task = asyncio.create_task(client.post("/v1/compact/run", json=body))
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert record.hub.has_active_producer is True

        concurrent_resp = await client.post("/v1/compact/run", json=body)
        assert concurrent_resp.status_code == 200
        assert '"reason": "session_busy"' in concurrent_resp.text

        release.set()
        first_resp = await asyncio.wait_for(first_task, timeout=2)
        assert first_resp.status_code == 200
        assert "compact_completed" in first_resp.text

    assert record.hub.has_active_producer is False
    assert record.hub.close_reason == "manual_compact"

    replayed = [
        json.loads(frame[len("data: "):])
        async for frame in subscribe_session_hub(record.entry, after_sequence=0)
    ]
    timeline_events = [
        item["event"]
        for item in replayed
        if item.get("type") == "timeline_event" and isinstance(item.get("event"), dict)
    ]
    assert [ev["kind"] for ev in timeline_events] == [
        "compact_started",
        "compact_completed",
    ]
    assert timeline_events[0]["summary_message_id"] == "compact-restore-1"
    assert timeline_events[0]["trigger"] == "manual"
    assert timeline_events[0]["mode"] == "chat"
    assert timeline_events[1]["summary_message_id"] == "compact-restore-1"
    assert timeline_events[1]["trigger"] == "manual"
    assert timeline_events[1]["mode"] == "chat"
    assert "Restorable manual summary." in timeline_events[1]["text"]
