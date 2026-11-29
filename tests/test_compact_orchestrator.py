"""Tests for CompactOrchestrator."""
import asyncio

from backend.compact.orchestrator import CompactOrchestrator
from backend.compact.types import CompactEventKind, CompactRequest
from backend.config import CompactConfig, CompactionPromptsConfig


def make_config():
    return CompactConfig(
        max_summary_tokens=2000,
        temperature=0.0,
        top_p=0.9,
        validation_min_summary_chars=1,
        validation_min_summary_prompt_ratio=0.0,
        validation_require_summary_sections=False,
    )


def make_prompts():
    return CompactionPromptsConfig(
        status_message="Compressing",
        no_tools_preamble="NO TOOLS",
        main_prompt="9 sections",
        custom_instructions_header="USER INSTR",
        no_tools_trailer="NO TOOLS REMINDER",
        summary_envelope_preface="[PRE]",
        summary_envelope_suffix="[POST]",
    )


class FakeLLMService:
    """Returns predetermined chunks; optionally raises."""

    def __init__(self, chunks=None, raises=None):
        self.chunks = chunks or []
        self.raises = raises

    async def chat_stream_async(
        self,
        messages,
        max_new_tokens=None,
        temperature=None,
        top_p=None,
        tools=None,
        request_id=None,
        runtime_context=None,
    ):
        if self.raises:
            raise self.raises
        for c in self.chunks:
            yield {"content": c}


def run(coro):
    return asyncio.run(coro)


def test_successful_compact_emits_started_delta_completed():
    body = [{"role": "user", "content": "old conversation"}]
    req = CompactRequest(mode="chat", messages=body, trigger="manual")
    fake = FakeLLMService(chunks=["<analysis>think</analysis><summary>My summary</summary>"])
    orch = CompactOrchestrator(llm_service=fake, config=make_config(), prompts=make_prompts())
    events = run(_collect(orch.run_compact(req)))
    assert events[0].kind == CompactEventKind.STARTED
    assert any(e.kind == CompactEventKind.DELTA for e in events)
    assert events[-1].kind == CompactEventKind.COMPLETED
    assert "My summary" in events[-1].text


def test_llm_failure_yields_failed_event():
    req = CompactRequest(mode="chat", messages=[{"role": "user", "content": "x"}], trigger="manual")
    fake = FakeLLMService(raises=ConnectionError("backend down"))
    orch = CompactOrchestrator(llm_service=fake, config=make_config(), prompts=make_prompts())
    events = run(_collect(orch.run_compact(req)))
    assert events[0].kind == CompactEventKind.STARTED
    assert events[-1].kind == CompactEventKind.FAILED
    assert events[-1].metadata["reason"] == "llm_unreachable"
    # The exception type and message MUST be in metadata.error so the
    # user can diagnose WHY the LLM call failed (not just a generic
    # "llm_unreachable" label). The user reported the error was
    # uninformative before this assertion was added.
    assert "ConnectionError" in events[-1].metadata["error"]
    assert "backend down" in events[-1].metadata["error"]


def test_empty_summary_yields_failed_event():
    req = CompactRequest(mode="chat", messages=[{"role": "user", "content": "x"}], trigger="manual")
    fake = FakeLLMService(chunks=["<analysis>no summary</analysis>"])
    orch = CompactOrchestrator(llm_service=fake, config=make_config(), prompts=make_prompts())
    events = run(_collect(orch.run_compact(req)))
    assert events[-1].kind == CompactEventKind.FAILED
    assert events[-1].metadata["reason"] == "empty_summary"


def test_no_messages_yields_failed_event():
    """When neither body_messages (v2) nor messages (v1) is provided, the
    orchestrator must yield compact_failed with reason='no_messages'.
    The v1 'collect_error' reason was renamed in the v2 refactor (spec §5.1
    / Task 4): the helper that raised ValueError was inlined, so the
    surface reason now reflects the missing-input contract rather than
    a generic collect failure.
    """
    req = CompactRequest(mode="chat")
    fake = FakeLLMService(chunks=[])
    orch = CompactOrchestrator(llm_service=fake, config=make_config(), prompts=make_prompts())
    events = run(_collect(orch.run_compact(req)))
    assert events[0].kind == CompactEventKind.STARTED
    assert events[-1].kind == CompactEventKind.FAILED
    assert events[-1].metadata["reason"] == "no_messages"


def test_apply_compaction_called_on_success():
    """apply_compaction callback is invoked with the cleaned summary."""
    body = [{"role": "user", "content": "x"}]
    req = CompactRequest(mode="chat", messages=body, trigger="manual")
    fake = FakeLLMService(chunks=["<summary>Cleaned</summary>"])
    captured = {}

    def apply(req, sid, text):
        captured["sid"] = sid
        captured["text"] = text

    orch = CompactOrchestrator(
        llm_service=fake,
        config=make_config(),
        prompts=make_prompts(),
        apply_compaction=apply,
    )
    events = run(_collect(orch.run_compact(req)))
    assert events[-1].kind == CompactEventKind.COMPLETED
    assert captured["text"] == "Summary:\nCleaned"
    assert captured["sid"].startswith("compact-")


def test_apply_compaction_failure_yields_failed_event():
    """If apply_compaction raises, the orchestrator yields compact_failed."""
    body = [{"role": "user", "content": "x"}]
    req = CompactRequest(mode="chat", messages=body, trigger="manual")
    fake = FakeLLMService(chunks=["<summary>Cleaned</summary>"])

    def apply(req, sid, text):
        raise RuntimeError("apply failed")

    orch = CompactOrchestrator(
        llm_service=fake,
        config=make_config(),
        prompts=make_prompts(),
        apply_compaction=apply,
    )
    events = run(_collect(orch.run_compact(req)))
    assert events[-1].kind == CompactEventKind.FAILED
    assert events[-1].metadata["reason"] == "apply_error"


async def _collect(agen):
    out = []
    async for ev in agen:
        out.append(ev)
    return out


def test_orchestrator_aborts_before_stream_during_stream_and_before_apply():
    # 1. Pre-aborted: LLM stream is never invoked
    called = []

    class _TrackingLLM:
        async def chat_stream_async(self, **kwargs):
            called.append(kwargs["request_id"])
            yield {"content": "<summary>Should not stream</summary>"}

    applied = []
    req = CompactRequest(mode="chat", messages=[{"role": "user", "content": "x"}], trigger="manual")
    orch = CompactOrchestrator(
        llm_service=_TrackingLLM(),
        config=make_config(),
        prompts=make_prompts(),
        apply_compaction=lambda *args: applied.append(args),
        is_aborted=lambda: True,
    )
    events = run(_collect(orch.run_compact(req)))
    assert called == []
    assert applied == []
    assert events[-1].kind == CompactEventKind.FAILED
    assert events[-1].metadata["reason"] == "aborted"

    # 2. Mid-stream abort: registers request_id, unregisters None in finally, never applies
    aborted_flag = {"value": False}
    seen_rids = []

    class _MidAbortLLM:
        async def chat_stream_async(self, **kwargs):
            yield {"content": "<summary>part1"}
            aborted_flag["value"] = True
            yield {"content": " part2</summary>"}

    orch2 = CompactOrchestrator(
        llm_service=_MidAbortLLM(),
        config=make_config(),
        prompts=make_prompts(),
        apply_compaction=lambda *args: applied.append(args),
        is_aborted=lambda: aborted_flag["value"],
        on_request_id=lambda rid: seen_rids.append(rid),
    )
    events2 = run(_collect(orch2.run_compact(req)))
    assert len(seen_rids) == 2
    assert seen_rids[0] is not None and seen_rids[0].startswith("compact-")
    assert seen_rids[1] is None
    assert applied == []
    assert events2[-1].kind == CompactEventKind.FAILED
    assert events2[-1].metadata["reason"] == "aborted"

    # 3. Abort flipped right before apply_compaction: never mutates session state
    post_stream_aborted = {"value": False}

    class _PostStreamAbortLLM:
        async def chat_stream_async(self, **kwargs):
            yield {"content": "<summary>Complete summary</summary>"}
            post_stream_aborted["value"] = True

    orch3 = CompactOrchestrator(
        llm_service=_PostStreamAbortLLM(),
        config=make_config(),
        prompts=make_prompts(),
        apply_compaction=lambda *args: applied.append(args),
        is_aborted=lambda: post_stream_aborted["value"],
    )
    events3 = run(_collect(orch3.run_compact(req)))
    assert applied == []
    assert events3[-1].kind == CompactEventKind.FAILED
    assert events3[-1].metadata["reason"] == "aborted"


def test_orchestrator_rejects_length_stream_done_false_unclosed_summary_and_tool_calls():
    class _ChunkLLM:
        def __init__(self, chunks):
            self._chunks = chunks

        async def chat_stream_async(self, **kwargs):
            for ch in self._chunks:
                yield ch

    req = CompactRequest(mode="chat", messages=[{"role": "user", "content": "x"}], trigger="manual")

    cases = [
        (
            [{"content": "<summary>cut off</summary>", "finish_reason": "length"}],
            "truncated_summary",
        ),
        (
            [{"content": "<summary>cut off</summary>"}, {"content": None, "stream_done": False}],
            "truncated_summary",
        ),
        (
            [{"content": "<summary>missing closing tag"}],
            "truncated_summary",
        ),
        (
            [
                {"content": "<summary>text</summary>"},
                {"content": None, "tool_calls": [{"id": "c1", "function": {"name": "read_file"}}]},
            ],
            "routing_or_tool_output",
        ),
    ]
    for chunks, expected_reason in cases:
        applied = []
        orch = CompactOrchestrator(
            llm_service=_ChunkLLM(chunks),
            config=make_config(),
            prompts=make_prompts(),
            apply_compaction=lambda *args: applied.append(args),
        )
        events = run(_collect(orch.run_compact(req)))
        assert applied == []
        assert events[-1].kind == CompactEventKind.FAILED
        assert events[-1].metadata["reason"] == expected_reason


def test_orchestrator_emits_summary_tokens_and_budget_metadata():
    class _UsageLLM:
        async def chat_stream_async(self, **kwargs):
            yield {"content": "<summary>Good summary</summary>"}
            yield {"usage": {"prompt_tokens": 900, "completion_tokens": 123, "cached_tokens": 400}}

    req = CompactRequest(
        mode="chat",
        messages=[{"role": "user", "content": "x"}],
        trigger="auto",
        original_tokens=15000,
        threshold=12000,
        strategy="performance",
    )
    orch = CompactOrchestrator(llm_service=_UsageLLM(), config=make_config(), prompts=make_prompts())
    events = run(_collect(orch.run_compact(req)))

    started = events[0]
    completed = events[-1]
    assert started.kind == CompactEventKind.STARTED
    assert started.metadata["original_tokens"] == 15000
    assert started.metadata["threshold"] == 12000
    assert started.metadata["strategy"] == "performance"

    assert completed.kind == CompactEventKind.COMPLETED
    assert completed.metadata["completion_tokens"] == 123
    assert completed.metadata["summary_tokens"] == 123
    assert completed.metadata["original_tokens"] == 15000
    assert completed.metadata["threshold"] == 12000
    assert completed.metadata["strategy"] == "performance"
