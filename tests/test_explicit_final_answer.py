"""End-to-end tests for cancelling the final_answer bypass (explicit final_answer & no-tool pause)."""
from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from unittest.mock import MagicMock

import pytest
from smolagents.memory import ActionStep
from smolagents.tools import Tool

from backend.agent.agent_runner import AgentRunner, AgentSession
from backend.agent.canonical_messages import canonicalize_model_messages
from backend.agent.tool_configuration import AgentToolConfigurationRequest
from backend.config import get_config
from backend.llm_service import GenerationResult


class _EchoTool(Tool):
    name = "read_file"
    description = "Fake read_file tool for protocol tests."
    inputs = {
        "file_path": {
            "type": "string",
            "description": "Path to read.",
        }
    }
    output_type = "string"

    def __init__(self):
        super().__init__()
        self.calls: list[str] = []

    def forward(self, file_path: str) -> str:
        self.calls.append(file_path)
        return f"contents of {file_path}"


def _build_runner_and_session(
    *,
    profile: str = "basic_agent",
    protocol: str = "qwen35-native",
    capture_raw_tool_calls: bool = False,
    business_tools: list[str] | None = None,
):
    cfg = deepcopy(get_config())
    cfg.model.model_type = "text"
    cfg.inference.tool_protocol = protocol
    cfg.inference.capture_raw_tool_calls = capture_raw_tool_calls
    cfg.agent.entry_agent_name = profile
    cfg.agent.enabled_agent_profiles = [
        "coordinator_1",
        "coordinator_2",
        "manager_agent",
        "basic_agent",
    ]
    cfg.compact.auto_trigger = False
    cfg.compact.prompt_control_enabled = True

    service = MagicMock()
    service.config = cfg
    service.active_backend = "sglang"
    service.get_stream_usage.return_value = None
    service.discard_stream_usage.return_value = None

    runner = AgentRunner(service, cfg)
    selected = business_tools if business_tools is not None else ["read_file"]
    snapshot = runner.tool_catalog.resolve_candidate(
        AgentToolConfigurationRequest(
            schema_version=2,
            catalog_revision=runner.tool_catalog.catalog_revision,
            manager_agent_tools=list(selected),
            basic_agent_tools=list(selected),
            manager_agent_mcp_servers=[],
            basic_agent_mcp_servers=[],
        )
    )
    session = AgentSession(
        session_id=f"explicit-fa-{profile}-{protocol}",
        agent=None,
        mode="tool_calling",
        current_agent_name=profile,
        tool_protocol=protocol,
    )
    session.tool_configuration_snapshot = snapshot
    agent = runner._build_profile_agent(profile, session=session)
    session.agent = session.active_agent = agent
    agent._agent_session = session
    return runner, session, agent, service


async def _collect_sse_payloads(stream) -> list[dict]:
    payloads: list[dict] = []
    async for raw in stream:
        if raw.startswith("data: "):
            payloads.append(json.loads(raw[6:]))
    return payloads


@pytest.mark.parametrize("protocol", ["qwen35-native", "legacy_text"])
@pytest.mark.parametrize("profile", ["manager_agent", "basic_agent"])
@pytest.mark.parametrize("business_tools", [[], ["read_file"]])
def test_execution_profiles_have_one_delivery_rule_and_expose_final_answer(
    protocol: str, profile: str, business_tools
):
    _runner, _session, agent, _service = _build_runner_and_session(
        profile=profile,
        protocol=protocol,
        business_tools=business_tools,
    )
    schemas = agent.model._request_tools(agent.tools_and_managed_agents) or []
    schema_by_name = {s["function"]["name"]: s["function"] for s in schemas}

    assert "final_answer" in schema_by_name
    assert "REQUIRED" in schema_by_name["final_answer"]["description"]
    assert "NEVER delivered" in schema_by_name["final_answer"]["description"]
    params = schema_by_name["final_answer"]["parameters"]
    assert params["required"] == ["answer"]
    assert params["properties"]["answer"]["type"] == "string"
    assert params["additionalProperties"] is False

    assert agent.system_prompt.count("final_answer") == 1
    assert "only tool" in agent.system_prompt
    assert "in `answer`" in agent.system_prompt


@pytest.mark.parametrize("protocol", ["qwen35-native", "legacy_text"])
@pytest.mark.parametrize("profile", ["coordinator_1", "coordinator_2"])
def test_coordinator_profiles_keep_final_answer_hidden(protocol: str, profile: str):
    _runner, _session, agent, _service = _build_runner_and_session(
        profile=profile,
        protocol=protocol,
    )
    schemas = agent.model._request_tools(agent.tools_and_managed_agents) or []
    names = {s["function"]["name"] for s in schemas}
    assert "final_answer" not in names
    assert "final_answer" not in agent.system_prompt


def test_native_provider_final_answer_emits_content_without_observation_and_reconciles_compact():
    runner, session, _agent, service = _build_runner_and_session(
        profile="basic_agent",
        protocol="qwen35-native",
        capture_raw_tool_calls=False,
    )

    def fake_chat(**kwargs):
        assert kwargs["stream"] is True
        return iter(
            [
                {"reasoning": "Organizing final report."},
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_fa_1",
                            "type": "function",
                            "function": {
                                "name": "final_answer",
                                "arguments": '{"answer": "Here is your final report."}',
                            },
                        }
                    ]
                },
            ]
        )

    service.chat.side_effect = fake_chat
    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "Give me a report", None))
    )

    thoughts = [
        p for p in payloads if p.get("type") == "agent_step" and p.get("step_type") == "thought"
    ]
    tool_calls = [
        p for p in payloads if p.get("type") == "agent_step" and p.get("step_type") == "tool_call"
    ]
    observations = [
        p for p in payloads if p.get("type") == "agent_step" and p.get("step_type") == "observation"
    ]
    contents = [p["content"] for p in payloads if p.get("type") == "content"]

    assert any("Organizing final report." in (t.get("content") or "") for t in thoughts)
    assert [tc["name"] for tc in tool_calls] == ["final_answer"]
    assert tool_calls[0]["input"] == {"answer": "Here is your final report."}
    assert observations == []
    assert contents == ["Here is your final report."]
    assert payloads[-1]["type"] == "done"

    # Canonical memory keeps concise tool receipt (not duplicating the full report)
    # and cache-first compact reconciliation succeeds.
    action_steps = [s for s in session.agent.memory.steps if isinstance(s, ActionStep)]
    assert len(action_steps) == 1
    assert action_steps[0].is_final_answer is True
    assert action_steps[0].canonical_tool_results[0].name == "final_answer"
    assert action_steps[0].canonical_tool_results[0].content == "Final answer delivered."

    compact_body = runner._build_cache_first_compact_body_messages(session)
    assert compact_body is not None
    assert compact_body[-2].role == "assistant"
    assert compact_body[-2].tool_calls[0]["function"]["name"] == "final_answer"
    assert compact_body[-1].role == "tool"
    assert compact_body[-1].name == "final_answer"
    assert compact_body[-1].content == "Final answer delivered."


def test_native_raw_xml_final_answer_emits_content_without_observation():
    runner, session, _agent, service = _build_runner_and_session(
        profile="manager_agent",
        protocol="qwen35-native",
        capture_raw_tool_calls=True,
    )

    xml_reply = (
        "Summary ready.\n"
        "<tool_call>\n"
        "<function=final_answer>\n"
        "<parameter=answer>\n"
        "Line 1\nLine 2\n"
        "</parameter>\n"
        "</function>\n"
        "</tool_call>"
    )
    service.chat.side_effect = lambda **kwargs: iter(
        [{"reasoning": "Checking synthesis."}, {"content": xml_reply}]
    )

    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "Synthesize", None))
    )

    tool_calls = [
        p for p in payloads if p.get("type") == "agent_step" and p.get("step_type") == "tool_call"
    ]
    observations = [
        p for p in payloads if p.get("type") == "agent_step" and p.get("step_type") == "observation"
    ]
    contents = [p["content"] for p in payloads if p.get("type") == "content"]

    assert [tc["name"] for tc in tool_calls] == ["final_answer"]
    assert observations == []
    assert contents == ["Line 1\nLine 2"]
    assert payloads[-1]["type"] == "done"


@pytest.mark.parametrize("protocol", ["qwen35-native", "legacy_text"])
@pytest.mark.parametrize("profile", ["manager_agent", "basic_agent"])
def test_no_tool_call_stays_at_last_thinking_step_without_final_content_or_looping(
    protocol: str, profile: str
):
    runner, session, _agent, service = _build_runner_and_session(
        profile=profile,
        protocol=protocol,
    )

    call_count = 0

    def fake_chat(**kwargs):
        nonlocal call_count
        call_count += 1
        return iter(
            [
                {"reasoning": "Thinking through the situation."},
                {"content": "I have some interim thoughts and will pause here."},
            ]
        )

    service.chat.side_effect = fake_chat
    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "Start working", None))
    )

    assert call_count == 1
    thoughts = [
        p for p in payloads if p.get("type") == "agent_step" and p.get("step_type") == "thought"
    ]
    tool_calls = [
        p for p in payloads if p.get("type") == "agent_step" and p.get("step_type") == "tool_call"
    ]
    contents = [p for p in payloads if p.get("type") == "content"]

    joined_thought = "".join(t.get("content") or "" for t in thoughts)
    assert "Thinking through the situation." in joined_thought
    assert "I have some interim thoughts and will pause here." in joined_thought
    assert tool_calls == []
    assert contents == []
    assert payloads[-1]["type"] == "done"

    action_steps = [s for s in session.agent.memory.steps if isinstance(s, ActionStep)]
    assert len(action_steps) == 1
    assert action_steps[0].is_final_answer is False

    if protocol == "qwen35-native":
        compact_body = runner._build_cache_first_compact_body_messages(session)
        assert compact_body is not None
        assert compact_body[-1].role == "assistant"
        assert compact_body[-1].content == "I have some interim thoughts and will pause here."
        assert compact_body[-1].reasoning_content == "Thinking through the situation."


def test_no_tool_call_reasoning_only_stays_at_thinking_step_and_reconciles_compact():
    runner, session, _agent, service = _build_runner_and_session(
        profile="basic_agent",
        protocol="qwen35-native",
    )
    service.chat.side_effect = lambda **kwargs: iter(
        [{"reasoning": "Pure internal reasoning while waiting."}]
    )

    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "Wait silently", None))
    )

    thoughts = [
        p for p in payloads if p.get("type") == "agent_step" and p.get("step_type") == "thought"
    ]
    contents = [p for p in payloads if p.get("type") == "content"]

    assert "".join(t.get("content") or "" for t in thoughts) == "Pure internal reasoning while waiting."
    assert contents == []
    assert payloads[-1]["type"] == "done"

    compact_body = runner._build_cache_first_compact_body_messages(session)
    assert compact_body is not None
    assert compact_body[-1].role == "assistant"
    assert compact_body[-1].content == ""
    assert compact_body[-1].reasoning_content == "Pure internal reasoning while waiting."


def test_multi_step_tool_then_no_tool_call_stops_at_second_thinking_step_and_accepts_next_turn():
    runner, session, agent, service = _build_runner_and_session(
        profile="basic_agent",
        protocol="qwen35-native",
        business_tools=["read_file"],
    )
    fake_read = _EchoTool()
    agent.tools["read_file"] = fake_read

    turn1_responses = iter(
        [
            [
                {"reasoning": "First inspect the file."},
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_read_1",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": '{"file_path": "/tmp/demo.txt"}',
                            },
                        }
                    ]
                },
            ],
            [
                {"reasoning": "Read complete, pausing with notes."},
                {"content": "Noted the file contents, awaiting further input."},
            ],
        ]
    )
    service.chat.side_effect = lambda **kwargs: iter(next(turn1_responses))

    turn1_payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "Inspect demo", None))
    )
    assert fake_read.calls == ["/tmp/demo.txt"]
    assert [p for p in turn1_payloads if p.get("type") == "content"] == []
    assert any(
        p.get("type") == "agent_step"
        and p.get("step_type") == "observation"
        and "contents of /tmp/demo.txt" in (p.get("content") or "")
        for p in turn1_payloads
    )
    assert turn1_payloads[-1]["type"] == "done"

    # Follow-up user turn succeeds in the same session and calls final_answer.
    service.chat.side_effect = lambda **kwargs: iter(
        [
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_fa_2",
                        "type": "function",
                        "function": {
                            "name": "final_answer",
                            "arguments": '{"answer": "Now delivering final summary."}',
                        },
                    }
                ]
            }
        ]
    )
    turn2_payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "Please summarize now", None))
    )
    assert [p["content"] for p in turn2_payloads if p.get("type") == "content"] == [
        "Now delivering final summary."
    ]
    assert [
        p
        for p in turn2_payloads
        if p.get("type") == "agent_step" and p.get("step_type") == "observation"
    ] == []

    serialized = canonicalize_model_messages(agent.write_memory_to_messages())
    roles = [m.role for m in serialized]
    assert roles == ["system", "user", "assistant", "tool", "assistant", "user", "assistant", "tool"]


def test_mixed_final_answer_and_other_tool_is_rejected_before_execution_then_recovers():
    runner, session, agent, service = _build_runner_and_session(
        profile="basic_agent",
        protocol="qwen35-native",
        business_tools=["read_file"],
    )
    fake_read = _EchoTool()
    agent.tools["read_file"] = fake_read

    responses = iter(
        [
            [
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_bad_1",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": '{"file_path": "/tmp/should-not-run.txt"}',
                            },
                        },
                        {
                            "index": 1,
                            "id": "call_bad_2",
                            "type": "function",
                            "function": {
                                "name": "final_answer",
                                "arguments": '{"answer": "Premature answer"}',
                            },
                        },
                    ]
                }
            ],
            [
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_good_fa",
                            "type": "function",
                            "function": {
                                "name": "final_answer",
                                "arguments": '{"answer": "Recovered standalone answer."}',
                            },
                        }
                    ]
                }
            ],
        ]
    )
    service.chat.side_effect = lambda **kwargs: iter(next(responses))

    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "Do task", None))
    )

    assert fake_read.calls == []
    error_observations = [
        p
        for p in payloads
        if p.get("type") == "agent_step"
        and p.get("step_type") == "observation"
        and "final_answer must be called alone" in (p.get("content") or "")
    ]
    assert len(error_observations) == 1
    assert [p["content"] for p in payloads if p.get("type") == "content"] == [
        "Recovered standalone answer."
    ]


def test_run_sync_without_tool_call_returns_empty_answer_without_crashing():
    runner, session, agent, service = _build_runner_and_session(
        profile="basic_agent",
        protocol="qwen35-native",
    )
    agent.stream_outputs = False
    service.chat.side_effect = lambda **kwargs: GenerationResult(
        text="Thinking note only.",
        reasoning_content="Internal note.",
    )

    result = asyncio.run(runner._run_basic_sync(session, "Think quietly", None))

    assert result["answer"] == ""
    assert len(result["steps"]) == 1
    assert result["steps"][0]["thought"] == "Thinking note only."
    assert "observation" not in result["steps"][0]


def test_run_sync_with_final_answer_returns_answer_and_omits_final_answer_observation():
    runner, session, agent, service = _build_runner_and_session(
        profile="basic_agent",
        protocol="qwen35-native",
    )
    agent.stream_outputs = False
    service.chat.side_effect = lambda **kwargs: GenerationResult(
        text="",
        tool_calls=[
            {
                "id": "call_sync_fa",
                "type": "function",
                "function": {
                    "name": "final_answer",
                    "arguments": '{"answer": "Sync final answer."}',
                },
            }
        ],
    )

    result = asyncio.run(runner._run_basic_sync(session, "Answer sync", None))

    assert result["answer"] == "Sync final answer."
    assert len(result["steps"]) == 1
    assert result["steps"][0]["tool_calls"][0]["name"] == "final_answer"
    assert "observation" not in result["steps"][0]


def test_coordinator_2_still_delivers_natural_language_directly_without_final_answer():
    runner, session, _agent, service = _build_runner_and_session(
        profile="coordinator_2",
        protocol="qwen35-native",
    )
    service.chat.side_effect = lambda **kwargs: iter(
        [{"content": "Direct natural chat answer from coordinator_2."}]
    )

    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "Hi there", None))
    )

    chat_deltas = [
        p["event"]["text"]
        for p in payloads
        if p.get("type") == "timeline_event"
        and p.get("event", {}).get("kind") == "message_delta"
        and p.get("event", {}).get("display") == "chat_bubble"
    ]
    assert "".join(chat_deltas) == "Direct natural chat answer from coordinator_2."
    assert payloads[-1]["type"] == "done"
