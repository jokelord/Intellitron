"""Comprehensive unit and integration tests for async long-timeout tool execution."""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from copy import deepcopy
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from smolagents.memory import ActionStep
from smolagents.tools import Tool

from backend.agent.agent_runner import (
    AgentRunner,
    AgentSession,
    _create_tool_wrapper,
)
from backend.agent.async_tool_manager import (
    AsyncToolResultStep,
    format_timeout_seconds,
)
from backend.agent.canonical_messages import canonicalize_model_messages
from backend.agent.tool_configuration import AgentToolConfigurationRequest
from backend.agent.tool_feedback_omission import (
    PLACEHOLDER,
    commit_historical_tool_feedback,
    projected_async_result_content,
)
from backend.config import (
    AsyncToolExecutionConfig,
    ConfigLoader,
    ToolFeedbackOmissionConfig,
    get_config,
)
from backend.security.capabilities import build_session_capability
from backend.tools.sys_ops import exec_command


class _GatedTimeoutTool(Tool):
    """Test tool declaring `timeout` with deterministic gate control."""

    name = "exec_command"
    description = "Gated fake exec_command tool for async lifecycle tests."
    inputs = {
        "command": {"type": "string", "description": "Command to run."},
        "timeout": {
            "type": "number",
            "nullable": True,
            "description": "Timeout in seconds.",
            "default": 60,
        },
    }
    output_type = "string"

    def __init__(
        self,
        *,
        gate: threading.Event | None = None,
        started_event: threading.Event | None = None,
        output_fn=None,
    ):
        super().__init__()
        self.gate = gate
        self.started_event = started_event
        self.output_fn = output_fn
        self.calls: list[tuple[str, float | None]] = []
        self._lock = threading.Lock()

    def forward(self, command: str, timeout: float | None = 60) -> str:
        with self._lock:
            self.calls.append((command, timeout))
        if self.started_event is not None:
            self.started_event.set()
        if self.gate is not None:
            self.gate.wait(timeout=5.0)
        if callable(self.output_fn):
            return self.output_fn(command, timeout)
        return f"Executed: {command}"


class _SyncReadTool(Tool):
    name = "read_file"
    description = "Sync fake read_file tool."
    inputs = {
        "file_path": {"type": "string", "description": "Path to read."},
    }
    output_type = "string"

    def __init__(self, on_call=None):
        super().__init__()
        self.calls: list[str] = []
        self.on_call = on_call

    def forward(self, file_path: str) -> str:
        self.calls.append(file_path)
        if callable(self.on_call):
            self.on_call(file_path)
        return f"contents of {file_path}"


def _build_runner_and_session(
    *,
    profile: str = "basic_agent",
    protocol: str = "qwen35-native",
    business_tools: list[str] | None = None,
    async_enabled: bool = True,
    async_threshold: float = 120.0,
    max_steps: int = 10,
    work_dir: Path | None = None,
    with_real_capability: bool = False,
    session_id: str | None = None,
):
    cfg = deepcopy(get_config())
    cfg.model.model_type = "text"
    cfg.inference.tool_protocol = protocol
    cfg.inference.capture_raw_tool_calls = False
    cfg.agent.entry_agent_name = profile
    cfg.agent.max_steps = max_steps
    cfg.agent.async_tool_execution = AsyncToolExecutionConfig(
        enabled=async_enabled,
        timeout_threshold_seconds=async_threshold,
    )
    if work_dir is not None:
        cfg.agent.work_dir = str(work_dir)
        cfg.agent.termination_grace_seconds = 0.5
        cfg.agent.command_cwd_allowlist = [str(work_dir)]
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
    selected = (
        business_tools if business_tools is not None else ["exec_command", "read_file"]
    )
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
    sid = session_id or f"async-test-{profile}-{protocol}"
    capability = (
        build_session_capability(cfg, session_id=sid, mode="tool_calling")
        if with_real_capability
        else None
    )
    session = AgentSession(
        session_id=sid,
        agent=None,
        mode="tool_calling",
        capability=capability,
        current_agent_name=profile,
        tool_protocol=protocol,
    )
    session.tool_configuration_snapshot = snapshot
    agent = runner._build_profile_agent(profile, session=session)
    session.agent = session.active_agent = agent
    agent._agent_session = session
    runner.sessions._sessions[sid] = session
    return runner, session, agent, service


def _native_call(call_id: str, name: str, args: dict, *, index: int = 0) -> dict:
    return {
        "index": index,
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(args, ensure_ascii=False),
        },
    }


def _legacy_call_text(calls: list[tuple[str, dict]]) -> str:
    blocks = [
        json.dumps({"name": name, "arguments": args}, ensure_ascii=False, indent=2)
        for name, args in calls
    ]
    return "<<TOOL_CALL>>\n" + "\n\n".join(blocks) + "\n<<END_TOOL_CALL>>"


async def _collect_sse_payloads(stream) -> list[dict]:
    payloads: list[dict] = []
    async for raw in stream:
        if raw.startswith("data: "):
            payloads.append(json.loads(raw[6:]))
    return payloads


# ============================================================
# 1. Config & Prompt Tests
# ============================================================


def test_real_yaml_loads_async_tool_execution_config():
    cfg = ConfigLoader().load(reload=True)
    assert cfg.agent.async_tool_execution.enabled is True
    assert cfg.agent.async_tool_execution.timeout_threshold_seconds == 120.0


def test_async_tool_execution_config_validation(tmp_path):
    assert AsyncToolExecutionConfig().enabled is True
    assert AsyncToolExecutionConfig().timeout_threshold_seconds == 120.0
    assert (
        AsyncToolExecutionConfig(enabled=False, timeout_threshold_seconds=45).timeout_threshold_seconds
        == 45.0
    )
    assert format_timeout_seconds(120.0) == "120"
    assert format_timeout_seconds(0.5) == "0.5"

    with pytest.raises(ValueError, match="enabled"):
        AsyncToolExecutionConfig(enabled="true")  # type: ignore[arg-type]
    for bad in (True, False, 0, -10, "120", float("nan"), float("inf")):
        with pytest.raises(ValueError, match="timeout_threshold_seconds"):
            AsyncToolExecutionConfig(timeout_threshold_seconds=bad)  # type: ignore[arg-type]

    # Verify ConfigLoader reads custom YAML threshold and rejects invalid YAML values.
    repo_root = Path(__file__).resolve().parents[1]
    real_cfg_dir = repo_root / "config"
    overall = yaml.safe_load((real_cfg_dir / "config-overall.yaml").read_text(encoding="utf-8"))
    op_data = yaml.safe_load(
        (real_cfg_dir / "config-agent-operation.yaml").read_text(encoding="utf-8")
    )
    temp_op = tmp_path / "config-agent-operation.yaml"
    temp_overall = tmp_path / "config-overall.yaml"

    overall_abs = {}
    for k, v in overall.items():
        if isinstance(v, str):
            overall_abs[k] = str((repo_root / v).resolve())
        else:
            overall_abs[k] = v
    overall_abs["agent_operation"] = str(temp_op)
    temp_overall.write_text(yaml.safe_dump(overall_abs, allow_unicode=True), encoding="utf-8")

    op_data["agent"]["async_tool_execution"] = {
        "enabled": False,
        "timeout_threshold_seconds": 75,
    }
    temp_op.write_text(yaml.safe_dump(op_data, allow_unicode=True), encoding="utf-8")
    loaded = ConfigLoader(config_path=temp_overall).load(reload=True)
    assert loaded.agent.async_tool_execution.enabled is False
    assert loaded.agent.async_tool_execution.timeout_threshold_seconds == 75.0

    op_data["agent"]["async_tool_execution"] = {"enabled": True, "timeout_threshold_seconds": -1}
    temp_op.write_text(yaml.safe_dump(op_data, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ValueError, match="timeout_threshold_seconds"):
        ConfigLoader(config_path=temp_overall).load(reload=True)

    # Reload real singleton config so other tests see canonical defaults.
    ConfigLoader().load(reload=True)


@pytest.mark.parametrize("protocol", ["qwen35-native", "legacy_text"])
@pytest.mark.parametrize("profile", ["manager_agent", "basic_agent"])
def test_prompts_render_dynamic_async_threshold_without_leaking_unselected_tools(
    protocol: str, profile: str
):
    _runner, _session, agent, _service = _build_runner_and_session(
        profile=profile,
        protocol=protocol,
        business_tools=[],
        async_enabled=True,
        async_threshold=180.0,
    )
    prompt = agent.system_prompt
    assert "Asynchronous long-timeout tool execution" in prompt
    assert "180s" in prompt
    assert "<background_tool_result" in prompt
    assert "exec_command" not in prompt
    assert "web_fetch" not in prompt
    assert "web_search" not in prompt

    _runner2, _session2, agent_off, _service2 = _build_runner_and_session(
        profile=profile,
        protocol=protocol,
        business_tools=[],
        async_enabled=False,
        async_threshold=180.0,
    )
    assert "Asynchronous long-timeout tool execution" not in agent_off.system_prompt

    for enabled in (False, True):
        _, _, selected, _ = _build_runner_and_session(
            profile=profile, protocol=protocol, business_tools=["exec_command"],
            async_enabled=enabled, async_threshold=180,
        )
        assert selected.system_prompt.count("final_answer") == 1
        assert "使用 exec_command 时遵守受限 shell" in selected.system_prompt
        assert ("stateful vision_desktop commands stay synchronous" in selected.system_prompt) == enabled
        if not enabled:
            assert "后台异步" not in selected.system_prompt
            assert "<background_tool_result" not in selected.system_prompt

    cfg = ConfigLoader().load(reload=True)
    assert "<background_tool_result>" in cfg.agent_prompts.compaction.compact_user_instruction
    assert "<background_tool_result>" in cfg.agent_prompts.compaction.compact_control_user_instruction


# ============================================================
# 2. Synchronous Boundary (< threshold or disabled)
# ============================================================


@pytest.mark.parametrize("protocol", ["qwen35-native", "legacy_text"])
def test_short_timeout_and_default_timeout_stay_strictly_synchronous(protocol: str):
    runner, session, agent, service = _build_runner_and_session(
        protocol=protocol,
        async_enabled=True,
        async_threshold=120.0,
    )
    fake_exec = _GatedTimeoutTool(output_fn=lambda cmd, t: f"SYNC_OK:{cmd}:{t}")
    agent.tools["exec_command"] = fake_exec

    turns = iter(
        [
            (
                [{"tool_calls": [_native_call("c1", "exec_command", {"command": "echo a", "timeout": 119})]}]
                if protocol == "qwen35-native"
                else [{"content": _legacy_call_text([("exec_command", {"command": "echo a", "timeout": 119})])}]
            ),
            (
                [{"tool_calls": [_native_call("c2", "exec_command", {"command": "echo b"})]}]
                if protocol == "qwen35-native"
                else [{"content": _legacy_call_text([("exec_command", {"command": "echo b"})])}]
            ),
            (
                [{"tool_calls": [_native_call("c3", "final_answer", {"answer": "All sync done."})]}]
                if protocol == "qwen35-native"
                else [{"content": _legacy_call_text([("final_answer", {"answer": "All sync done."})])}]
            ),
        ]
    )
    service.chat.side_effect = lambda **kwargs: iter(next(turns))

    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "run sync", None))
    )
    assert fake_exec.calls == [("echo a", 119), ("echo b", 60)]
    assert not any(isinstance(s, AsyncToolResultStep) for s in agent.memory.steps)
    obs_events = [
        p["content"]
        for p in payloads
        if p.get("type") == "agent_step" and p.get("step_type") == "observation"
    ]
    assert any("SYNC_OK:echo a:119" in o for o in obs_events)
    assert any("SYNC_OK:echo b:60" in o for o in obs_events)
    assert not any("Background Tool Started" in o for o in obs_events)
    assert any(p.get("type") == "content" and p.get("content") == "All sync done." for p in payloads)


def test_disabled_async_config_runs_long_timeout_synchronously():
    runner, session, agent, service = _build_runner_and_session(
        protocol="qwen35-native",
        async_enabled=False,
        async_threshold=120.0,
    )
    fake_exec = _GatedTimeoutTool(output_fn=lambda cmd, t: f"SYNC_LONG:{cmd}:{t}")
    agent.tools["exec_command"] = fake_exec

    turns = iter(
        [
            [{"tool_calls": [_native_call("c1", "exec_command", {"command": "long", "timeout": 300})]}],
            [{"tool_calls": [_native_call("c2", "final_answer", {"answer": "Done sync."})]}],
        ]
    )
    service.chat.side_effect = lambda **kwargs: iter(next(turns))

    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "run disabled", None))
    )
    assert not any(isinstance(s, AsyncToolResultStep) for s in agent.memory.steps)
    obs_events = [
        p["content"]
        for p in payloads
        if p.get("type") == "agent_step" and p.get("step_type") == "observation"
    ]
    assert obs_events == ["SYNC_LONG:long:300"]


# ============================================================
# 3. Two-Phase Async Execution + Concurrent Other Tool + Compact & Qwen4 Check
# ============================================================


@pytest.mark.parametrize("protocol", ["qwen35-native", "legacy_text"])
def test_long_timeout_two_phase_concurrent_tool_compact_and_qwen4_template(protocol: str):
    runner, session, agent, service = _build_runner_and_session(
        protocol=protocol,
        async_enabled=True,
        async_threshold=120.0,
    )
    bg_gate = threading.Event()
    bg_started = threading.Event()
    bg_finished = threading.Event()

    fake_exec = _GatedTimeoutTool(
        gate=bg_gate,
        started_event=bg_started,
        output_fn=lambda cmd, t: "Successfully installed numpy==2.1.0",
    )

    def _on_read_file(_path):
        assert bg_started.wait(timeout=2.0)
        assert not bg_gate.is_set()
        bg_gate.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if not agent._active_async_tool_manager.has_running_jobs():
                bg_finished.set()
                break
            time.sleep(0.01)

    fake_read = _SyncReadTool(on_call=_on_read_file)
    agent.tools["exec_command"] = fake_exec
    agent.tools["read_file"] = fake_read

    captured_messages_per_turn: list[list] = []

    turn_responses = [
        (
            [{"reasoning": "Start long install"}, {"tool_calls": [_native_call("c1", "exec_command", {"command": "uv pip install numpy", "timeout": 120})]}]
            if protocol == "qwen35-native"
            else [{"content": _legacy_call_text([("exec_command", {"command": "uv pip install numpy", "timeout": 120})])}]
        ),
        (
            [{"reasoning": "Inspect requirements while installing"}, {"tool_calls": [_native_call("c2", "read_file", {"file_path": "requirements.txt"})]}]
            if protocol == "qwen35-native"
            else [{"content": _legacy_call_text([("read_file", {"file_path": "requirements.txt"})])}]
        ),
        (
            [{"reasoning": "Install succeeded, report now"}, {"tool_calls": [_native_call("c3", "final_answer", {"answer": "numpy==2.1.0 installed and requirements.txt checked."})]}]
            if protocol == "qwen35-native"
            else [{"content": _legacy_call_text([("final_answer", {"answer": "numpy==2.1.0 installed and requirements.txt checked."})])}]
        ),
    ]
    turn_idx = [0]

    def _fake_chat(**kwargs):
        captured_messages_per_turn.append(list(kwargs["messages"]))
        idx = turn_idx[0]
        turn_idx[0] += 1
        return iter(turn_responses[idx])

    service.chat.side_effect = _fake_chat

    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "install numpy and read reqs", None))
    )
    assert bg_finished.is_set()
    assert fake_read.calls == ["requirements.txt"]

    # Step 2 must have seen Message 1 (running_in_background) BEFORE Message 2 existed.
    step2_texts = [str(m.content) for m in captured_messages_per_turn[1]]
    assert any("running_in_background" in t and "job_id=bg_1" in t for t in step2_texts)
    assert not any('job_id="bg_1"' in t for t in step2_texts)
    assert not any("Successfully installed numpy==2.1.0" in t for t in step2_texts)

    # Step 3 must have seen Message 2 with complete observation!
    step3_msgs = captured_messages_per_turn[2]
    assert any(
        "<background_tool_result" in str(m.content)
        and 'job_id="bg_1"' in str(m.content)
        and 'status="completed"' in str(m.content)
        and "Successfully installed numpy==2.1.0" in str(m.content)
        for m in step3_msgs
    )

    if protocol == "qwen35-native":
        roles_turn3 = [m.role for m in step3_msgs]
        assert roles_turn3 == [
            "system",
            "user",
            "assistant",
            "tool",      # Msg 1 for c1
            "assistant",
            "tool",      # read_file for c2
            "user",      # Msg 2 (AsyncToolResultStep)
        ]
        assert step3_msgs[3].tool_call_id == "c1"
        assert step3_msgs[5].tool_call_id == "c2"

        # Verify native Compact tail validator accepts this exact canonical history!
        compact_body = runner._build_cache_first_compact_body_messages(session)
        assert compact_body is not None
        assert any("<background_tool_result" in str(m.content) for m in compact_body)

        # Verify Qwen4ChatEncoder renders the full message sequence cleanly if checkpoint exists.
        qwen4_dir = Path("~/Project/LLM-weight/Qwen4-35B-A3B-NVFP4").expanduser()
        if (qwen4_dir / "encoding_qwen4.py").is_file():
            import sys
            if str(qwen4_dir) not in sys.path:
                sys.path.insert(0, str(qwen4_dir))
            from encoding_qwen4 import Qwen4ChatEncoder
            from backend.agent.canonical_messages import message_to_template

            class _DummyTok:
                def tokenize_segment(self, text, *, allow_special=False):
                    return [0]
                def decode(self, ids, **kw):
                    return ""

            enc = Qwen4ChatEncoder(_DummyTok())
            wire = [
                message_to_template(m)
                for m in canonicalize_model_messages(agent.write_memory_to_messages())
            ]
            rendered = enc.render_string(wire, add_generation_prompt=True)
            assert "<|im_start|>tool\n[Background Tool Started]" in rendered
            assert "<background_tool_result" in rendered

    assert any(
        p.get("type") == "content"
        and p.get("content") == "numpy==2.1.0 installed and requirements.txt checked."
        for p in payloads
    )


# ============================================================
# 4. Pause-Without-Tool-Call Waits and Wakes Automatically
# ============================================================


@pytest.mark.parametrize("protocol", ["qwen35-native", "legacy_text"])
def test_pause_without_tool_call_waits_for_background_job_and_wakes(protocol: str):
    runner, session, agent, service = _build_runner_and_session(
        protocol=protocol,
        async_enabled=True,
        async_threshold=120.0,
    )
    bg_gate = threading.Event()
    bg_started = threading.Event()
    fake_exec = _GatedTimeoutTool(
        gate=bg_gate,
        started_event=bg_started,
        output_fn=lambda cmd, t: "Download finished: 100%",
    )
    agent.tools["exec_command"] = fake_exec

    turn_idx = [0]

    def _fake_chat(**kwargs):
        messages = kwargs["messages"]
        idx = turn_idx[0]
        turn_idx[0] += 1
        if idx == 0:
            return iter(
                [{"tool_calls": [_native_call("c1", "exec_command", {"command": "download", "timeout": 180})]}]
                if protocol == "qwen35-native"
                else [{"content": _legacy_call_text([("exec_command", {"command": "download", "timeout": 180})])}]
            )
        if idx == 1:
            def _delayed_release():
                assert bg_started.wait(timeout=2.0)
                time.sleep(0.15)
                bg_gate.set()

            threading.Thread(target=_delayed_release, daemon=True).start()
            return iter([{"content": "Waiting for background download to complete..."}])
        assert any("Download finished: 100%" in str(m.content) for m in messages)
        return iter(
            [{"tool_calls": [_native_call("c2", "final_answer", {"answer": "Download completed 100%."})]}]
            if protocol == "qwen35-native"
            else [{"content": _legacy_call_text([("final_answer", {"answer": "Download completed 100%."})])}]
        )

    service.chat.side_effect = _fake_chat

    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "download large file", None))
    )
    assert turn_idx[0] == 3
    obs_events = [
        p for p in payloads if p.get("type") == "agent_step" and p.get("step_type") == "observation"
    ]
    assert len(obs_events) == 2
    assert "running_in_background" in obs_events[0]["content"]
    assert obs_events[1].get("name") == "exec_command"
    assert "Download finished: 100%" in obs_events[1]["content"]
    assert any(
        p.get("type") == "content" and p.get("content") == "Download completed 100%."
        for p in payloads
    )


def test_pause_without_tool_call_still_ends_turn_once_no_background_jobs_remain():
    runner, session, agent, service = _build_runner_and_session(
        protocol="qwen35-native",
        async_enabled=True,
        async_threshold=120.0,
    )
    bg_gate = threading.Event()
    fake_exec = _GatedTimeoutTool(gate=bg_gate, output_fn=lambda cmd, t: "BG_DONE")
    agent.tools["exec_command"] = fake_exec

    turn_idx = [0]

    def _fake_chat(**kwargs):
        idx = turn_idx[0]
        turn_idx[0] += 1
        if idx == 0:
            return iter([{"tool_calls": [_native_call("c1", "exec_command", {"command": "work", "timeout": 120})]}])
        if idx == 1:
            threading.Timer(0.1, bg_gate.set).start()
            return iter([{"content": "Pausing to wait for bg_1."}])
        return iter([{"content": "Stopping without final_answer."}])

    service.chat.side_effect = _fake_chat
    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "run work", None))
    )
    assert turn_idx[0] == 3
    assert not any(p.get("type") == "content" for p in payloads)
    assert any(p.get("type") == "done" for p in payloads)


# ============================================================
# 5. Scheme A: Premature final_answer Interception
# ============================================================


def test_premature_final_answer_blocked_while_running_and_while_undelivered():
    runner, session, agent, service = _build_runner_and_session(
        protocol="qwen35-native",
        async_enabled=True,
        async_threshold=120.0,
    )
    bg_gate = threading.Event()
    bg_started = threading.Event()
    fake_exec = _GatedTimeoutTool(
        gate=bg_gate,
        started_event=bg_started,
        output_fn=lambda cmd, t: "BUILD_ARTIFACT_READY",
    )
    agent.tools["exec_command"] = fake_exec

    turn_idx = [0]

    def _fake_chat(**kwargs):
        messages = kwargs["messages"]
        idx = turn_idx[0]
        turn_idx[0] += 1
        if idx == 0:
            return iter([{"tool_calls": [_native_call("c1", "exec_command", {"command": "build", "timeout": 240})]}])
        if idx == 1:
            assert bg_started.wait(timeout=2.0)
            return iter([{"tool_calls": [_native_call("c2", "final_answer", {"answer": "Premature answer 1"})]}])
        if idx == 2:
            assert any("[final_answer blocked]" in str(m.content) and "bg_1" in str(m.content) for m in messages)
            bg_gate.set()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if agent._active_async_tool_manager.has_undelivered_completions():
                    break
                time.sleep(0.01)
            assert agent._active_async_tool_manager.has_undelivered_completions()
            return iter([{"tool_calls": [_native_call("c3", "final_answer", {"answer": "Premature answer 2"})]}])
        assert any("BUILD_ARTIFACT_READY" in str(m.content) for m in messages)
        return iter([{"tool_calls": [_native_call("c4", "final_answer", {"answer": "Final verified: BUILD_ARTIFACT_READY"})]}])

    service.chat.side_effect = _fake_chat
    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "build project", None))
    )
    assert turn_idx[0] == 4
    content_events = [p["content"] for p in payloads if p.get("type") == "content"]
    assert content_events == ["Final verified: BUILD_ARTIFACT_READY"]
    obs_events = [
        p["content"]
        for p in payloads
        if p.get("type") == "agent_step" and p.get("step_type") == "observation"
    ]
    blocked_obs = [o for o in obs_events if "[final_answer blocked]" in o]
    assert len(blocked_obs) == 2
    assert "Running background job(s):" in blocked_obs[0]
    assert "Pending undelivered background result(s): 1" in blocked_obs[1]


# ============================================================
# 6. Mixed Parallel Turn & Multiple Concurrent Async Tools
# ============================================================


@pytest.mark.parametrize(("raw", "status"), [
    ("ASYNC_MIXED_OK", "completed"),
    ("命令执行超时 (180 秒)", "timeout"),
])
def test_mixed_parallel_turn_async_and_sync_tools(raw, status):
    runner, session, agent, service = _build_runner_and_session(
        protocol="qwen35-native",
        async_enabled=True,
        async_threshold=120.0,
    )
    bg_gate = threading.Event()
    fake_exec = _GatedTimeoutTool(gate=bg_gate, output_fn=lambda cmd, t: raw)
    fake_read = _SyncReadTool()
    agent.tools["exec_command"] = fake_exec
    agent.tools["read_file"] = fake_read

    turn_idx = [0]
    step2_messages = []

    def _fake_chat(**kwargs):
        messages = kwargs["messages"]
        idx = turn_idx[0]
        turn_idx[0] += 1
        if idx == 0:
            return iter(
                [
                    {
                        "tool_calls": [
                            _native_call("c1", "exec_command", {"command": "slow-job", "timeout": 180}, index=0),
                            _native_call("c2", "read_file", {"file_path": "notes.md"}, index=1),
                        ]
                    }
                ]
            )
        if idx == 1:
            step2_messages.extend(messages)
            # Providers may reuse call IDs across model turns.
            return iter([{"tool_calls": [
                _native_call("c1", "read_file", {"file_path": "A"}, index=0),
                _native_call("c2", "read_file", {"file_path": "B"}, index=1),
            ]}])
        if idx == 2:
            bg_gate.set()
            return iter([{"content": "Waiting for slow-job."}])
        assert any(raw in str(m.content) for m in messages)
        return iter([{"tool_calls": [_native_call("c3", "final_answer", {"answer": "Mixed turn completed."})]}])

    service.chat.side_effect = _fake_chat
    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "mixed calls", None))
    )
    tool_msgs = [m for m in step2_messages if m.role == "tool"]
    assert [m.tool_call_id for m in tool_msgs] == ["c1", "c2"]
    assert "running_in_background" in str(tool_msgs[0].content)
    assert "contents of notes.md" in str(tool_msgs[1].content)
    first, second = [e["orchestration_id"] for e in payloads if e["type"] == "orchestration_plan"]
    assert first != second
    updates = [e for e in payloads if e["type"] == "orchestration_update"
               and e["orchestration_id"] == first and e["call_id"] == "c1"]
    assert [e["status"] for e in updates] == ["running", status]
    assert updates[-1]["result_preview"] == raw
    done = [e for e in payloads if e["type"] == "orchestration_done"]
    assert [e["orchestration_id"] for e in done] == [second, first]
    assert done[-1]["completed"] == (2 if status == "completed" else 1)
    assert done[-1]["timeout"] == (1 if status == "timeout" else 0)
    assert any(p.get("type") == "content" and p.get("content") == "Mixed turn completed." for p in payloads)


def test_multiple_concurrent_async_tools_wake_in_completion_order():
    runner, session, agent, service = _build_runner_and_session(
        protocol="qwen35-native",
        async_enabled=True,
        async_threshold=120.0,
    )
    gate_slow = threading.Event()
    gate_fast = threading.Event()

    def _run_cmd(cmd, timeout):
        if cmd == "slow":
            gate_slow.wait(timeout=5.0)
            return "SLOW_DONE"
        gate_fast.wait(timeout=5.0)
        return "FAST_DONE"

    agent.tools["exec_command"] = _GatedTimeoutTool(output_fn=_run_cmd)

    turn_idx = [0]

    def _fake_chat(**kwargs):
        messages = kwargs["messages"]
        idx = turn_idx[0]
        turn_idx[0] += 1
        if idx == 0:
            return iter(
                [
                    {
                        "tool_calls": [
                            _native_call("c_slow", "exec_command", {"command": "slow", "timeout": 200}, index=0),
                            _native_call("c_fast", "exec_command", {"command": "fast", "timeout": 150}, index=1),
                        ]
                    }
                ]
            )
        if idx == 1:
            threading.Timer(0.1, gate_fast.set).start()
            return iter([{"content": "Waiting for first job."}])
        if idx == 2:
            assert any("FAST_DONE" in str(m.content) for m in messages)
            assert not any("SLOW_DONE" in str(m.content) for m in messages)
            threading.Timer(0.1, gate_slow.set).start()
            return iter([{"content": "Fast done, still waiting for slow."}])
        assert any("SLOW_DONE" in str(m.content) for m in messages)
        return iter([{"tool_calls": [_native_call("c_fin", "final_answer", {"answer": "Both async jobs finished."})]}])

    service.chat.side_effect = _fake_chat
    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "two async jobs", None))
    )
    assert turn_idx[0] == 4
    async_steps = [s for s in agent.memory.steps if isinstance(s, AsyncToolResultStep)]
    assert [s.call_id for s in async_steps] == ["c_fast", "c_slow"]
    assert any(p.get("type") == "content" and p.get("content") == "Both async jobs finished." for p in payloads)


# ============================================================
# 7. Real exec_command Preflight, Real Subprocess Success, Timeout & Stop Abort
# ============================================================


def test_real_exec_command_preflight_denials_never_spawn_background_job(tmp_path):
    sid = "preflight-test-session"
    runner, session, agent, service = _build_runner_and_session(
        protocol="qwen35-native",
        async_enabled=True,
        async_threshold=120.0,
        work_dir=tmp_path,
        with_real_capability=True,
        session_id=sid,
    )
    assert session.capability is not None
    real_exec = _create_tool_wrapper(
        exec_command,
        "exec_command",
        runtime_config=session.capability.command_runtime_config(),
    )
    agent.tools["exec_command"] = real_exec

    turns = iter(
        [
            [{"tool_calls": [_native_call("c1", "exec_command", {"command": "rm -rf /", "timeout": 180})]}],
            [{"tool_calls": [_native_call("c2", "exec_command", {"command": "echo ok", "timeout": 99999})]}],
            [{"tool_calls": [_native_call("c3", "exec_command", {"command": "echo ok", "timeout": 180, "session_id": "hijack"})]}],
            [{"tool_calls": [_native_call("c4", "final_answer", {"answer": "All denied synchronously."})]}],
        ]
    )
    service.chat.side_effect = lambda **kwargs: iter(next(turns))

    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "test preflight", None))
    )
    assert not any(isinstance(s, AsyncToolResultStep) for s in agent.memory.steps)
    obs_events = [
        p["content"]
        for p in payloads
        if p.get("type") == "agent_step" and p.get("step_type") == "observation"
    ]
    assert len(obs_events) == 3
    assert all("Background Tool Started" not in o for o in obs_events)
    assert "命令被安全策略阻断" in obs_events[0]
    assert "invalid_timeout" in obs_events[1]
    # Native schema validation already blocks unknown internal parameters before execution;
    # also verify our async preflight helper directly blocks internal overrides & excludes vision_desktop.
    assert "unknown parameters ['session_id']" in obs_events[2]
    preflight_override = agent._preflight_async_tool_call(
        "exec_command",
        real_exec,
        {"command": "echo ok", "timeout": 180, "session_id": "hijack"},
    )
    assert preflight_override is not None and "internal_argument_override" in preflight_override

    from backend.agent.async_tool_manager import AsyncToolManager

    agent._active_async_tool_manager = AsyncToolManager(session_id=sid)
    try:
        assert (
            agent._resolve_async_tool_timeout(
                "exec_command",
                real_exec,
                {"command": "vision_desktop observe", "timeout": 180},
            )
            is None
        )
    finally:
        agent._active_async_tool_manager.cancel_and_join()
        agent._active_async_tool_manager = None


def test_real_exec_command_async_success_and_real_timeout(tmp_path):
    sid = "real-exec-async-session"
    runner, session, agent, service = _build_runner_and_session(
        protocol="qwen35-native",
        async_enabled=True,
        async_threshold=0.5,  # Custom threshold configured via AgentConfig
        work_dir=tmp_path,
        with_real_capability=True,
        session_id=sid,
    )
    assert session.capability is not None
    agent.tools["exec_command"] = _create_tool_wrapper(
        exec_command,
        "exec_command",
        runtime_config=session.capability.command_runtime_config(),
    )

    turn_idx = [0]

    def _fake_chat(**kwargs):
        messages = kwargs["messages"]
        idx = turn_idx[0]
        turn_idx[0] += 1
        if idx == 0:
            return iter(
                [
                    {
                        "tool_calls": [
                            _native_call(
                                "c_ok",
                                "exec_command",
                                {
                                    "command": "python3 -c 'import time; time.sleep(0.2); print(\"REAL_PKG_OK\")'",
                                    "timeout": 3.0,
                                },
                            )
                        ]
                    }
                ]
            )
        if idx == 1:
            return iter([{"content": "Waiting for python install..."}])
        if idx == 2:
            assert any(
                "REAL_PKG_OK" in str(m.content) and 'status="completed"' in str(m.content)
                for m in messages
            )
            return iter(
                [
                    {
                        "tool_calls": [
                            _native_call(
                                "c_to",
                                "exec_command",
                                {
                                    "command": "sleep 10",
                                    "timeout": 0.6,
                                },
                            )
                        ]
                    }
                ]
            )
        if idx == 3:
            return iter([{"content": "Waiting for timeout test..."}])
        assert any(
            "命令执行超时 (0.6 秒)" in str(m.content) and 'status="timeout"' in str(m.content)
            for m in messages
        )
        return iter(
            [
                {
                    "tool_calls": [
                        _native_call(
                            "c_fin",
                            "final_answer",
                            {"answer": "Observed both real success and real timeout."},
                        )
                    ]
                }
            ]
        )

    service.chat.side_effect = _fake_chat
    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "test real exec", None))
    )
    async_steps = [s for s in agent.memory.steps if isinstance(s, AsyncToolResultStep)]
    assert len(async_steps) == 2
    assert async_steps[0].status == "completed"
    assert "REAL_PKG_OK" in async_steps[0].raw_observation
    assert async_steps[1].status == "timeout"
    assert "命令执行超时 (0.6 秒)" in async_steps[1].raw_observation
    assert any(
        p.get("type") == "content"
        and p.get("content") == "Observed both real success and real timeout."
        for p in payloads
    )


def test_stop_abort_kills_real_background_subprocess_and_preserves_prior_async_step(tmp_path):
    sid = "stop-abort-async-session"
    runner, session, agent, service = _build_runner_and_session(
        protocol="qwen35-native",
        async_enabled=True,
        async_threshold=1.0,
        work_dir=tmp_path,
        with_real_capability=True,
        session_id=sid,
    )
    assert session.capability is not None
    agent.tools["exec_command"] = _create_tool_wrapper(
        exec_command,
        "exec_command",
        runtime_config=session.capability.command_runtime_config(),
    )

    pid_file = tmp_path / "bg_child.pid"
    long_cmd = (
        f"python3 -c 'import os, pathlib, time; "
        f"pathlib.Path({json.dumps(str(pid_file))}).write_text(str(os.getpid())); "
        f"time.sleep(30)'"
    )
    turn_idx = [0]

    def _fake_chat(**kwargs):
        messages = kwargs["messages"]
        idx = turn_idx[0]
        turn_idx[0] += 1
        if idx == 0:
            return iter(
                [
                    {
                        "tool_calls": [
                            _native_call("c1", "exec_command", {"command": "echo FIRST_OK", "timeout": 2.0})
                        ]
                    }
                ]
            )
        if not any('job_id="bg_1"' in str(m.content) for m in messages):
            return iter([{"content": "Waiting for first job."}])
        if not any("job_id=bg_2 " in str(m.content) for m in messages):
            return iter([{"tool_calls": [
                _native_call("c2", "exec_command", {"command": long_cmd, "timeout": 180})
            ]}])
        return iter([{"content": "Waiting on long sleep..."}])

    service.chat.side_effect = _fake_chat

    async def _run_and_stop():
        captured_scopes: set[str] = set()
        stopped = False

        async def _consume():
            nonlocal stopped
            events = []
            async for raw in runner._run_basic_stream(session, "stop test", None):
                captured_scopes.update(session.capture_active_run_scopes())
                if raw.startswith("data: "):
                    events.append(json.loads(raw[6:]))
                if not stopped and pid_file.exists():
                    await asyncio.sleep(0.15)
                    stopped = True
                    runner.abort_session(sid)
            return events

        async def _watchdog_abort():
            nonlocal stopped
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not stopped:
                if pid_file.exists():
                    await asyncio.sleep(0.15)
                    if not stopped:
                        stopped = True
                        captured_scopes.update(session.capture_active_run_scopes())
                        runner.abort_session(sid)
                        return
                await asyncio.sleep(0.05)

        started = time.monotonic()
        consume_task = asyncio.create_task(_consume())
        watchdog_task = asyncio.create_task(_watchdog_abort())
        events = await consume_task
        await watchdog_task
        assert await asyncio.to_thread(session.wait_for_run_scopes, captured_scopes)
        elapsed = time.monotonic() - started
        return events, elapsed

    events, elapsed = asyncio.run(_run_and_stop())
    assert elapsed < 5.0
    assert pid_file.exists()
    pid = int(pid_file.read_text().strip())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)

    assert any(e.get("type") == "aborted" for e in events)
    async_steps = [s for s in agent.memory.steps if isinstance(s, AsyncToolResultStep)]
    assert [(s.call_id, s.status) for s in async_steps] == [("c1", "completed"), ("c2", "aborted")]
    assert "FIRST_OK" in async_steps[0].raw_observation
    session.clear_abort()
    next_messages = []
    def follow_up(**kwargs):
        next_messages.extend(kwargs["messages"])
        return iter([{"tool_calls": [_native_call("c3", "final_answer", {"answer": "Stopped."})]}])
    service.chat.side_effect = follow_up
    asyncio.run(_collect_sse_payloads(runner._run_basic_stream(session, "What happened?", None)))
    assert [m.tool_call_id for m in next_messages if m.role == "tool"] == ["c1", "c2"]
    assert any(m.role == "user" and 'call_id="c2" status="aborted"' in str(m.content)
               for m in next_messages)


# ============================================================
# 8. Tool Feedback Omission & run_sync Extraction
# ============================================================


def test_tool_feedback_omission_and_sync_extraction_for_async_steps():
    runner, session, agent, _service = _build_runner_and_session(
        protocol="qwen35-native",
        async_enabled=True,
        async_threshold=120.0,
    )
    large_ok = "X" * 300
    large_timeout = "命令执行超时 (120 秒) " + ("Y" * 300)
    ok_step = AsyncToolResultStep(
        job_id="bg_1",
        call_id="c1",
        tool_name="exec_command",
        status="completed",
        elapsed_seconds=2.5,
        timeout_seconds=120.0,
        raw_observation=large_ok,
        content=f"<background_tool_result>{large_ok}</background_tool_result>",
    )
    timeout_step = AsyncToolResultStep(
        job_id="bg_2",
        call_id="c2",
        tool_name="exec_command",
        status="timeout",
        elapsed_seconds=120.0,
        timeout_seconds=120.0,
        raw_observation=large_timeout,
        content=f"<background_tool_result>{large_timeout}</background_tool_result>",
    )
    agent.memory.steps.extend([ok_step, timeout_step])

    extracted = runner._extract_sync_steps(agent)
    assert len(extracted) == 2
    assert extracted[0]["type"] == "async_tool_result"
    assert extracted[0]["job_id"] == "bg_1"
    assert extracted[1]["status"] == "timeout"

    omitted = commit_historical_tool_feedback(
        session, ToolFeedbackOmissionConfig(enabled=True, threshold_chars=100)
    )
    assert omitted == 1
    assert projected_async_result_content(ok_step) == PLACEHOLDER
    assert ok_step.content.endswith("</background_tool_result>")
    assert projected_async_result_content(timeout_step) == timeout_step.content

    serialized = agent.write_memory_to_messages()
    assert serialized[-2].role == "user"
    assert serialized[-2].content == PLACEHOLDER
    assert serialized[-1].role == "user"
    assert large_timeout in serialized[-1].content


def test_max_steps_reached_cancels_running_background_subprocess_without_waiting(tmp_path):
    sid = "max-steps-cancel-async-session"
    runner, session, agent, service = _build_runner_and_session(
        protocol="qwen35-native",
        async_enabled=True,
        async_threshold=1.0,
        max_steps=2,
        work_dir=tmp_path,
        with_real_capability=True,
        session_id=sid,
    )
    assert session.capability is not None
    agent.tools["exec_command"] = _create_tool_wrapper(
        exec_command,
        "exec_command",
        runtime_config=session.capability.command_runtime_config(),
    )
    pid_file = tmp_path / "max_steps_child.pid"
    long_cmd = (
        f"python3 -c 'import os, pathlib, time; "
        f"pathlib.Path({json.dumps(str(pid_file))}).write_text(str(os.getpid())); "
        f"time.sleep(30)'"
    )
    turn_idx = [0]

    def _fake_chat(**kwargs):
        idx = turn_idx[0]
        turn_idx[0] += 1
        if idx == 0:
            return iter(
                [
                    {
                        "tool_calls": [
                            _native_call("c1", "exec_command", {"command": long_cmd, "timeout": 180})
                        ]
                    }
                ]
            )
        # Wait until child PID file is written so we prove the real subprocess started.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not pid_file.exists():
            time.sleep(0.02)
        return iter([{"tool_calls": [_native_call("c2", "final_answer", {"answer": "Too early."})]}])

    service.chat.side_effect = _fake_chat
    started = time.monotonic()
    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "max steps test", None))
    )
    elapsed = time.monotonic() - started
    assert elapsed < 5.0
    assert pid_file.exists()
    pid = int(pid_file.read_text().strip())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert service.chat.call_count == 2
    assert not [p for p in payloads if p["type"] in ("content", "error")]
    assert any("[final_answer blocked]" in p.get("content", "") for p in payloads)
    assert [s.status for s in agent.memory.steps if isinstance(s, AsyncToolResultStep)] == ["aborted"]
    assert any(p.get("type") == "done" for p in payloads)


def test_web_fetch_ssrf_preflight_denial_and_coordinator_unaffected():
    runner, session, agent, service = _build_runner_and_session(
        protocol="qwen35-native",
        business_tools=["web_fetch"],
        async_enabled=True,
        async_threshold=120.0,
    )
    turns = iter(
        [
            [
                {
                    "tool_calls": [
                        _native_call(
                            "c1",
                            "web_fetch",
                            {"url": "http://127.0.0.1:8080/internal", "timeout": 120},
                        )
                    ]
                }
            ],
            [
                {
                    "tool_calls": [
                        _native_call("c2", "final_answer", {"answer": "Blocked private fetch."})
                    ]
                }
            ],
        ]
    )
    service.chat.side_effect = lambda **kwargs: iter(next(turns))
    payloads = asyncio.run(
        _collect_sse_payloads(runner._run_basic_stream(session, "fetch loopback", None))
    )
    assert not any(isinstance(s, AsyncToolResultStep) for s in agent.memory.steps)
    obs = [
        p["content"]
        for p in payloads
        if p.get("type") == "agent_step" and p.get("step_type") == "observation"
    ]
    assert len(obs) == 1
    assert "Background Tool Started" not in obs[0]
    assert "Failed to fetch webpage:" in obs[0]

    # Coordinator profiles must remain unaffected (no async prompt block, no async activation).
    for coord_profile in ("coordinator_1", "coordinator_2"):
        _r, _s, coord_agent, _svc = _build_runner_and_session(
            profile=coord_profile,
            protocol="qwen35-native",
            business_tools=[],
            async_enabled=True,
            async_threshold=120.0,
        )
        assert "Asynchronous long-timeout tool execution" not in coord_agent.system_prompt



def test_child_pause_without_final_report_fails_dispatch_and_reuses_context():
    runner, manager, _, service = _build_runner_and_session(
        profile="manager_agent", with_real_capability=True,
    )
    service.chat.side_effect = [
        iter([{"content": "Internal child thought."}]),
        iter([{"tool_calls": [_native_call("report", "final_answer", {"answer": "Child report."})]}]),
    ]

    async def dispatch(call_id):
        return await runner._dispatching_parallel_agent_for_session(
            manager, "reviewer", "Review the material and return your report.",
            turn_dispatch_id=call_id, call_id=call_id,
        )

    first = asyncio.run(dispatch("first"))
    assert first.status == "failed"
    assert "without a final_answer report" in first.error
    assert not first.final_report
    child_id = runner._make_child_identity_id(manager.session_id, "reviewer")
    child_session = runner.sessions.get(child_id)
    assert child_session.has_run and not child_session.run_in_progress
    assert any(r.payload.get("status") == "failed" for r in child_session.event_hub._journal)
    second = asyncio.run(dispatch("second"))
    assert second.status == "completed"
    assert second.final_report == "Child report."
    assert runner.sessions.get(child_id) is child_session
    reused_messages = service.chat.call_args.kwargs["messages"]
    assert any("Internal child thought." in str(m.content) for m in reused_messages)


def test_partial_background_launch_failure_preserves_native_sibling_receipts(monkeypatch):
    runner, session, agent, service = _build_runner_and_session()
    agent.tools["exec_command"] = _GatedTimeoutTool()
    original_start = threading.Thread.start

    def fail_second_launch(thread):
        if thread.name == "async-tool-exec_command-bg_2":
            raise RuntimeError("worker unavailable")
        return original_start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_second_launch)
    def chat(**kwargs):
        if service.chat.call_count == 1:
            return iter([{"tool_calls": [
                _native_call("launched", "exec_command", {"command": "A", "timeout": 180}),
                _native_call("denied", "exec_command", {"command": "B", "timeout": 180}, index=1),
            ]}])
        messages = kwargs["messages"]
        receipts = [m for m in messages if m.role == "tool"]
        assert [m.tool_call_id for m in receipts] == ["launched", "denied"]
        assert "running_in_background" in receipts[0].content
        assert "worker unavailable" in receipts[1].content
        if not any('call_id="launched" status="completed"' in str(m.content) for m in messages):
            return iter([{"content": "Waiting for A."}])
        return iter([{"tool_calls": [_native_call("final", "final_answer", {"answer": "One launched."})]}])

    service.chat.side_effect = chat
    events = asyncio.run(_collect_sse_payloads(runner._run_basic_stream(session, "Run jobs", None)))
    assert not [e for e in events if e["type"] == "error"]
    assert [s.call_id for s in agent.memory.steps if isinstance(s, AsyncToolResultStep)] == ["launched"]
    summary, = [e for e in events if e["type"] == "orchestration_done"]
    assert (summary["completed"], summary["failed"]) == (1, 1)


def test_shutdown_preserves_success_returned_by_tool_racing_the_abort_signal():
    from backend.agent.agent_runner import run_abort_manager
    from backend.agent.async_tool_manager import AsyncToolManager

    manager = AsyncToolManager()
    started = threading.Event()

    def finish_after_signal(command, timeout):
        started.set()
        assert run_abort_manager.get_event(manager.abort_scope_id).wait(2)
        return "Committed before shutdown"

    manager.submit("original", "exec_command", _GatedTimeoutTool(output_fn=finish_after_signal),
                   {"command": "A", "timeout": 180}, 180)
    assert started.wait(2)
    manager.cancel_and_join()
    job, = manager.drain_completed()
    assert (job.status, job.raw_observation) == ("completed", "Committed before shutdown")
