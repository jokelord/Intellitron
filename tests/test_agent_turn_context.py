"""Receipts are bound to top-level Agent tasks and preserved through serialization."""

from datetime import datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from smolagents.memory import TaskStep

from backend.llm_service import GenerationResult
from backend.request_lifecycle import RequestLifecycleRegistry
from test_agent_local_memory_integration import ENRICHED, RAW, app_for, make_runner

WHEN = datetime.fromisoformat("2026-12-12T07:08:09.123456+05:30")
STAMP = WHEN.isoformat()


def text(message):
    if isinstance(message.content, str):
        return message.content
    return "".join(part.get("text", "") for part in message.content)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("profile", ["basic_agent", "manager_agent", "coordinator_2", "coordinator_1"])
@pytest.mark.parametrize("memory", [True, False])
def test_agent_receipt_uses_api_entry_time_only_in_outbound_task(monkeypatch, profile, stream, memory):
    runner, service = make_runner(profile, "qwen35-native")
    monkeypatch.setattr("backend.api.agent.capture_receipt", lambda: WHEN)
    sid = str(uuid4())
    with TestClient(app_for(runner, RequestLifecycleRegistry())) as client:
        response = client.post("/v1/agent/chat", json={
            "session_id": sid, "message": RAW, "stream": stream, "enable_local_memory": memory,
            "context_messages": [{"role": "user", "content": RAW}],
        })
    assert response.status_code == 200, response.text
    assert STAMP not in response.text
    assert "[Turn context]" not in response.text
    messages = service.chat.call_args.kwargs["messages"]
    assert "Current local time:" not in text(messages[0])
    assert STAMP not in text(messages[0])
    assert len([m for m in messages if m.role == "user"]) == 1
    task = text(messages[-1])
    assert (ENRICHED if memory else RAW) in task
    assert task.count(STAMP) == int(profile != "coordinator_1")
    assert task.count("final_answer") == int(profile in {"manager_agent", "basic_agent"})
    assert runner.local_memory_service.calls[0][0] == RAW
    session = runner.sessions.get(sid)
    assert all(STAMP not in s.task for s in session.agent.memory.steps if isinstance(s, TaskStep))


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["legacy_text", "qwen35-native"])
async def test_repeated_sends_keep_first_receipt_through_memory_clear(monkeypatch, protocol):
    from types import SimpleNamespace
    runner, service = make_runner("basic_agent", protocol)
    runner.local_memory_service.config = SimpleNamespace(
        enabled=True, retrieval=SimpleNamespace(clear_historical_memories=True))
    monkeypatch.setattr("backend.agent.agent_runner.capture_receipt", lambda: WHEN)
    sid = str(uuid4())
    await runner.run_sync(sid, RAW, enable_local_memory=True)
    first = service.chat.call_args.kwargs["messages"]
    first_task = text(first[-1])
    assert ENRICHED + "\n\n[Turn context]" in first_task
    assert STAMP in first_task
    await runner.run_sync(sid, RAW, enable_local_memory=True)
    second = service.chat.call_args.kwargs["messages"]
    assert text(first[0]) == text(second[0])
    tasks = [text(m) for m in second if m.role == "user"]
    assert tasks == [first_task.replace(ENRICHED, RAW), first_task.replace(STAMP, STAMP + " (receipt 2 at this instant)")]
    assert all(t.count("final_answer") == 1 for t in tasks)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("replacement", ["", "Use this task instead."])
async def test_handoff_keeps_receipt_with_profile_specific_reminder(monkeypatch, stream, replacement):
    runner, service = make_runner("coordinator_2", "qwen35-native")
    monkeypatch.setattr("backend.agent.agent_runner.capture_receipt", lambda: WHEN)
    handoff = (
        "<tool_call>\n<function=basic_agent>\n"
        f"<parameter=task>\n{replacement}\n</parameter>\n"
        "<parameter=additional_args>\n{}\n</parameter>\n</function>\n</tool_call>"
    )
    outputs = iter([handoff, "Finished."])
    def chat(**kwargs):
        output = next(outputs)
        return iter([{"content": output}]) if kwargs.get("stream") else GenerationResult(text=output)
    service.chat.side_effect = chat
    sid = str(uuid4())
    if stream:
        _ = [frame async for frame in runner.run_stream(sid, RAW)]
    else:
        await runner.run_sync(sid, RAW)
    assert runner.sessions.get(sid).current_agent_name == "basic_agent"
    first, second = [call.kwargs["messages"] for call in service.chat.call_args_list]
    assert STAMP in text(first[-1]) and "final_answer" not in text(first[-1])
    assert text(first[-1]) == text(second[1])
    task = text(second[-1])
    assert (replacement or RAW) in task
    assert task.count(STAMP) == 1 and task.count("final_answer") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["legacy_text", "qwen35-native"])
async def test_tool_loop_preserves_exact_user_block_and_leaves_results_alone(protocol):
    from test_explicit_final_answer import _EchoTool, _build_runner_and_session

    runner, session, agent, service = _build_runner_and_session(protocol=protocol, business_tools=["read_file"])
    tool = _EchoTool()
    agent.tools["read_file"] = tool
    if protocol == "qwen35-native":
        read = "<tool_call>\n<function=read_file>\n<parameter=file_path>\n/tmp/demo.txt\n</parameter>\n</function>\n</tool_call>"
        done = "<tool_call>\n<function=final_answer>\n<parameter=answer>\nDone.\n</parameter>\n</function>\n</tool_call>"
    else:
        read = '<<TOOL_CALL>>\n{"name":"read_file","arguments":{"file_path":"/tmp/demo.txt"}}\n<<END_TOOL_CALL>>'
        done = '<<TOOL_CALL>>\n{"name":"final_answer","arguments":{"answer":"Done."}}\n<<END_TOOL_CALL>>'
    outputs = iter([read, done])
    service.chat.side_effect = lambda **kwargs: iter([{"content": next(outputs)}])
    outcome = await runner._run_basic_sync(session, RAW, None, turn_stamp=STAMP)
    assert outcome["answer"] == "Done."
    assert tool.calls == ["/tmp/demo.txt"]
    initial, follow_up = [call.kwargs["messages"] for call in service.chat.call_args_list]
    assert text(initial[-1]).count(STAMP) == 1
    assert text(initial[-1]) == text(follow_up[1])
    assert "contents of /tmp/demo.txt" in text(follow_up[-1])
    assert "[Turn context]" not in text(follow_up[-1])
    assert follow_up[-1].role == ("tool" if protocol == "qwen35-native" else "user")


@pytest.mark.asyncio
async def test_child_assignment_and_imported_tasks_do_not_receive_turn_context():
    runner, service = make_runner()
    sid = str(uuid4())
    session = runner.get_or_create_session(sid, None)
    session.is_child_context = True
    _ = [e async for e in runner._run_basic_stream(session, "Child assignment", None)]
    assert "[Turn context]" not in text(service.chat.call_args.kwargs["messages"][-1])
    sid = str(uuid4())
    await runner.run_sync(sid, "[Turn context]", context_messages=[
        {"role": "user", "content": "Imported task"},
        {"role": "assistant", "content": "An old answer."},
        {"role": "user", "content": "[Turn context]"},
    ])
    messages = service.chat.call_args.kwargs["messages"]
    assert "Imported task" in text(messages[1])
    assert "[Turn context]" not in text(messages[1])
    assert text(messages[-1]).count("[Turn context]") == 2
