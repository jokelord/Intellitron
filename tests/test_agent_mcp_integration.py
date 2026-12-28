"""Real stdio calls through admission, native parser and Agent executor."""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
import pytest

from backend.agent.agent_runner import AgentRunner
from backend.agent.tool_configuration import AgentToolConfigurationRequest
from backend.config import get_config
from backend.mcp.config import MCPConfig
from backend.mcp.runtime import MCPRuntime
from smolagents.memory import ActionStep
from smolagents.models import ChatMessage
from smolagents.monitoring import Timing
from test_mcp_transport import server, command_config


@pytest.mark.parametrize('error_kind', ['catalog', 'value'])
def test_failed_agent_startup_shuts_down_discovered_mcp_runtime(tmp_path, monkeypatch, access_security, error_kind):
    import backend.main as main
    from backend.agent.tool_configuration import AgentToolConfigurationError
    from backend.security.environment_builder import CommandRuntimeConfig
    config = configuration(tmp_path)
    config.mcp = MCPConfig((server(tmp_path),))
    from dataclasses import replace
    config.local_memory = replace(config.local_memory, enabled=False)
    monkeypatch.setattr(main, 'config', config)
    monkeypatch.setattr(main, '_validate_ocr_worker_count', lambda *_: None)
    monkeypatch.setattr(main, 'get_llm_service', lambda: SimpleNamespace(initialize=lambda: False))
    monkeypatch.setattr('backend.compact.tokenizer.TokenCounter.get', lambda **_: None)
    monkeypatch.setattr(CommandRuntimeConfig, 'from_agent_config', lambda _: command_config(tmp_path))
    def fail_runner(*args, **kwargs):
        assert kwargs['mcp_runtime'].catalog.get_server('fixture').available
        if error_kind == 'catalog':
            raise AgentToolConfigurationError('invalid_tool_configuration', 'invalid selected catalog')
        raise ValueError('invalid selected catalog')
    monkeypatch.setattr('backend.agent.agent_runner.AgentRunner', fail_runner)
    async def run():
        try:
            with pytest.raises(ValueError, match='invalid selected catalog'):
                async with main.lifespan(main.app):
                    pytest.fail('startup should fail')
            assert not main.app.state.mcp_runtime.thread.is_alive()
        finally:
            if main.app.state.mcp_runtime.thread.is_alive():
                await main.app.state.mcp_runtime.shutdown()
            await main.app.state.local_memory_service.shutdown()
    asyncio.run(run())


def configuration(tmp_path):
    config = deepcopy(get_config())
    config.agent.entry_agent_name = 'basic_agent'
    config.agent.enabled_agent_profiles = ['manager_agent', 'basic_agent']
    config.agent.max_agent_switches_per_turn = 10
    config.agent.session_temp_base_dir = str(tmp_path / 'sessions')
    config.agent.session_disposal_timeout_seconds = 3
    config.inference.tool_protocol = 'qwen35-native'
    return config


def selection(runner, manager=(), basic=('fixture',)):
    return AgentToolConfigurationRequest(schema_version=2,
        catalog_revision=runner.tool_catalog.catalog_revision,
        manager_agent_tools=[], basic_agent_tools=[],
        manager_agent_mcp_servers=list(manager), basic_agent_mcp_servers=list(basic))


def admit(runner):
    stage = runner.stage_agent_request_admission(None, 'tool_calling', None, 0,
                                                tool_configuration=selection(runner))
    session, scope = runner._begin_staged_agent_request(stage, 'tool_calling', lambda *_: None)
    return stage, session, scope


def execute(runner, session, scope, name, arguments):
    agent = session.agent
    runner._bind_tool_runtime_context(agent, session.session_id, scope, session.capability)
    transcript = native_call('call_mcp_tool', {'server': 'fixture', 'name': name, 'arguments': arguments})
    resolution = agent.model._resolve_assistant_control(transcript, None, agent.tools_and_managed_agents)
    message = ChatMessage(role='assistant', content=transcript, tool_calls=list(resolution.tool_calls))
    step = ActionStep(step_number=1, timing=Timing(start_time=0, end_time=.1),
                      model_output=transcript, model_output_message=message)
    agent._retain_native_output(step, transcript)
    events = list(agent.process_tool_calls(message, step))
    agent.memory.steps.append(step)
    return step, events


def native_call(name, arguments):
    parameters = ''.join('<parameter=' + key + '>\n' +
                         (value if isinstance(value, str) else json.dumps(value)) +
                         '\n</parameter>\n' for key, value in arguments.items())
    return '<tool_call>\n<function=' + name + '>\n' + parameters + '</function>\n</tool_call>'


def test_real_runner_state_reuse_profile_switch_and_context_isolation(tmp_path):
    async def run():
        runtime = MCPRuntime(MCPConfig((server(tmp_path),)), command_config(tmp_path))
        await runtime.start()
        runner = AgentRunner(SimpleNamespace(), configuration(tmp_path), mcp_runtime=runtime)
        stage, first, scope = admit(runner)
        stage2, second, other_scope = admit(runner)
        try:
            assert not runtime.connections  # admission/profile/budget operations are pure
            step, _ = await asyncio.to_thread(execute, runner, first, scope, 'state', {'value': 73})
            assert step.canonical_tool_results[0].status == 'completed'
            assert '73' in step.canonical_tool_results[0].content
            frozen = [message for message in first.agent.write_memory_to_messages() if message.role == 'tool'][0]
            prefix = (frozen.name, frozen.tool_call_id, frozen.content)
            runner._activate_profile_agent(first, 'manager_agent')
            assert not any(name.startswith('mcp__') for name in first.agent.tools)
            runner._activate_profile_agent(first, 'basic_agent')
            step, _ = await asyncio.to_thread(execute, runner, first, scope, 'state', {})
            assert '73' in step.canonical_tool_results[0].content
            retained = [message for message in first.agent.write_memory_to_messages() if message.role == 'tool'][0]
            assert (retained.name, retained.tool_call_id, retained.content) == prefix
            step, _ = await asyncio.to_thread(execute, runner, second, other_scope, 'state', {})
            assert json.loads(step.canonical_tool_results[0].content)['content'][0]['text'] == '0'
            step, _ = await asyncio.to_thread(execute, runner, first, scope, 'error', {})
            assert step.canonical_tool_results[0].status == 'failed'
            assert 'diagnostic one' in step.canonical_tool_results[0].content
            assert 'diagnostic two' in step.canonical_tool_results[0].content
        finally:
            first.finish_run(scope); second.finish_run(other_scope)
            runner.rollback_agent_request_stage(stage); runner.rollback_agent_request_stage(stage2)
            assert (await runner.shutdown()).ok
        assert not runtime.thread.is_alive()
    asyncio.run(run())


def test_real_runner_delete_while_mcp_blocked_cancels_before_barrier(tmp_path):
    async def run():
        runtime = MCPRuntime(MCPConfig((server(tmp_path, cancel_grace_seconds=.1),)), command_config(tmp_path))
        await runtime.start()
        runner = AgentRunner(SimpleNamespace(), configuration(tmp_path), mcp_runtime=runtime)
        stage, session, scope = admit(runner)
        def worker():
            try:
                return execute(runner, session, scope, 'wait', {'seconds': 10})
            finally:
                session.finish_run(scope)
        call = asyncio.create_task(asyncio.to_thread(worker))
        try:
            for _ in range(200):
                if any(invocation.sent for invocation in runtime._pending.values()):
                    break
                await asyncio.sleep(.01)
            assert runtime._pending
            result = await asyncio.wait_for(runner.dispose_session(session.session_id), 3)
            step, _ = await asyncio.wait_for(call, 1)
            assert result['status'] == 'disposed'
            assert step.canonical_tool_results[0].status == 'aborted'
            assert 'cancelled and cleaned' in step.canonical_tool_results[0].content
            assert runner.sessions.get(session.session_id) is None
        finally:
            runner.rollback_agent_request_stage(stage)
            assert (await runtime.shutdown()).ok
    asyncio.run(run())


def test_real_public_agent_producer_acceptance_recovery_and_request_conflict(tmp_path):
    from unittest.mock import MagicMock
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from backend.llm_service import GenerationResult
    from backend.request_lifecycle import RequestLifecycleRegistry
    from backend.session_hub_runtime import SessionHubRuntime
    from test_agent_local_memory_integration import app_for
    async def run():
        runtime = MCPRuntime(MCPConfig((server(tmp_path),)), command_config(tmp_path))
        await runtime.start()
        config = configuration(tmp_path)
        config.compact.enabled = False
        service = MagicMock(config=config, active_backend='sglang')
        service.get_stream_usage.return_value = {}
        outputs = iter([native_call('call_mcp_tool', {'server': 'fixture', 'name': 'state', 'arguments': {'value': 29}}), 'Saved answer.'])
        requests = []
        def chat(**kwargs):
            requests.append(kwargs)
            text = next(outputs)
            return iter([{'content': text}]) if kwargs.get('stream') else GenerationResult(text=text)
        service.chat.side_effect = chat
        runner = AgentRunner(service, config, mcp_runtime=runtime, session_hub_runtime=SessionHubRuntime())
        registry = RequestLifecycleRegistry()
        sid, rid = str(uuid4()), str(uuid4())
        payload = dict(session_id=sid, request_id=rid, message='Set state using the exposed tool.', stream=True,
                       tool_configuration=selection(runner).model_dump())
        try:
            with TestClient(app_for(runner, registry)) as client:
                response = client.post('/v1/agent/chat', json=payload)
                assert response.status_code == 200, response.text
                assert 'Saved answer.' in response.text
                session = runner.sessions.get(sid)
                accepted = session.event_hub.find_payloads_by_fields({'type': 'request_accepted'})
                assert len(accepted) == 1
                assert accepted[0].payload['request_id'] == rid
                assert accepted[0].payload['tool_configuration']['basic_agent_mcp_servers'] == ['fixture']
                assert accepted[0].payload['tool_configuration']['schema_version'] == 2
                assert not session.event_hub.find_payloads_by_fields({'type': 'orchestration_plan'})
                calls = session.event_hub.find_payloads_by_fields({'type': 'agent_step', 'step_type': 'tool_call'})
                assert [record.payload['name'] for record in calls] == ['call_mcp_tool']
                observations = session.event_hub.find_payloads_by_fields({'type': 'agent_step', 'step_type': 'observation'})
                result = json.loads(observations[0].payload['content'])
                assert (result['server'], result['name'], result['status']) == ('fixture', 'state', 'completed')
                done = session.event_hub.find_payloads_by_fields({'type': 'done'})
                assert len(done) == 1 and done[0].payload['request_id'] == rid
                replay = client.get(f'/v1/agent/session/{sid}/events?after_sequence=0')
                assert replay.status_code == 200
                assert '"basic_agent_mcp_servers": ["fixture"]' in replay.text
                payload['tool_configuration']['basic_agent_mcp_servers'] = []
                conflict = client.post('/v1/agent/chat', json=payload)
                assert conflict.status_code == 409
                assert len(requests) == 2
                assert requests[0]['tools'] == requests[1]['tools']
        finally:
            assert (await runner.shutdown()).ok
    asyncio.run(run())


def test_real_manager_dispatch_parser_child_mcp_state_isolation(tmp_path):
    from unittest.mock import MagicMock
    from backend.llm_service import GenerationResult
    from backend.session_hub_runtime import SessionHubRuntime
    async def run():
        runtime = MCPRuntime(MCPConfig((server(tmp_path),)), command_config(tmp_path))
        await runtime.start()
        config = configuration(tmp_path)
        config.agent.entry_agent_name = 'manager_agent'
        config.compact.enabled = False
        service = MagicMock(config=config, active_backend='sglang')
        service.get_stream_usage.return_value = {}
        def chat(**kwargs):
            messages = kwargs['messages']
            if any(getattr(message, 'role', None) == 'tool' for message in messages):
                text = native_call('final_answer', {'answer': 'Child report complete.'})
            else:
                setting = any('set state 51' in str(getattr(message, 'content', '')) for message in messages)
                arguments = {'value': 51} if setting else {}
                text = native_call('call_mcp_tool', {'server': 'fixture', 'name': 'state', 'arguments': arguments})
            return iter([{'content': text}]) if kwargs.get('stream') else GenerationResult(text=text)
        service.chat.side_effect = chat
        runner = AgentRunner(service, config, mcp_runtime=runtime, session_hub_runtime=SessionHubRuntime())
        stage, parent, scope = admit(runner)
        runner._bind_tool_runtime_context(parent.agent, parent.session_id, scope, parent.capability)
        from backend.agent.agent_mailbox import AgentMailbox
        mailbox = AgentMailbox(
            owner=parent,
            run_id=scope,
            limit=config.agent.manager_agent_max_parallel_children,
            config=config.agent.mailbox,
        )
        parent.agent._active_mailbox = mailbox
        parent.agent._active_mailbox_endpoint = mailbox.manager
        parent.agent._assignments_pending_receipt = set()
        parent.agent._assignment_receipt_recorded = set()
        parent.agent._assignment_progress = {}
        parent.agent._dispatch_groups = {}
        parent.agent._active_child_workers = {}
        parent._active_mailbox = mailbox
        transcript = '\n'.join('<tool_call>\n<function=dispatching_parallel_agent>\n<parameter=child_id>\n' + name + '\n</parameter>\n<parameter=task>\n' + task + '\n</parameter>\n</function>\n</tool_call>' for name, task in [('child-a', 'Use the tool to set state 51 and report.'), ('child-b', 'Use the tool to read state and report.')])
        try:
            resolution = parent.agent.model._resolve_assistant_control(transcript, None, parent.agent.tools_and_managed_agents)
            message = ChatMessage(role='assistant', content=transcript, tool_calls=list(resolution.tool_calls))
            step = ActionStep(step_number=1, timing=Timing(start_time=0, end_time=.1))
            await asyncio.to_thread(lambda: list(parent.agent.process_tool_calls(message, step)))
            assert [r.status for r in step.canonical_tool_results] == ['running', 'running']

            def _await_two_results():
                import time
                delivered = []
                deadline = time.monotonic() + 10.0
                while len(delivered) < 2:
                    remaining = deadline - time.monotonic()
                    assert remaining > 0, f'timed out waiting for child results, got {len(delivered)}'
                    ready = mailbox.manager.inbox.take_ready()
                    if ready:
                        for out in parent.agent._commit_ready_items(ready):
                            if getattr(out, 'envelope', None) is not None and out.envelope.kind == 'result':
                                delivered.append(out.envelope)
                    else:
                        mailbox.manager.inbox.wait(check_abort=lambda: time.monotonic() >= deadline)
                return delivered

            delivered = await asyncio.to_thread(_await_two_results)
            assert {env.sender for env in delivered} == {'child-a', 'child-b'}
            assert all(env.status == 'completed' and env.body == 'Child report complete.' for env in delivered)
            children = [runner.sessions.get(runner.child_agent_sessions_by_key[(parent.session_id, name)]) for name in ('child-a', 'child-b')]
            values = []
            for child in children:
                assert child.capability.mcp_server_grants == parent.tool_configuration_snapshot.mcp_grants_for_profile('basic_agent')
                results = [result for action in child.agent.memory.steps for result in getattr(action, 'canonical_tool_results', ())]
                state_result = next(result for result in results if result.name == 'call_mcp_tool')
                assert state_result.status == 'completed', state_result.content
                values.append(json.loads(state_result.content)['content'][0]['text'])
            assert values == ['51', '0']
            assert all(slot.identity is not parent for slot in runtime.connections.values())
            assert len(runtime.connections) == 2
        finally:
            await asyncio.to_thread(runner._close_mailbox_run, mailbox, workers=parent.agent._active_child_workers, cancel=True)
            parent._active_mailbox = None
            parent.agent._active_mailbox = None
            parent.agent._active_mailbox_endpoint = None
            parent.finish_run(scope)
            assert (await runner.shutdown()).ok
    asyncio.run(run())


@pytest.mark.parametrize('protocol', ['legacy_text', 'qwen35-native'])
def test_same_server_batch_is_rejected_then_agent_corrects_without_side_effects(tmp_path, protocol):
    from unittest.mock import MagicMock
    from backend.llm_service import GenerationResult
    from backend.session_hub_runtime import SessionHubRuntime
    async def run():
        runtime = MCPRuntime(MCPConfig((server(tmp_path),)), command_config(tmp_path))
        await runtime.start()
        config = configuration(tmp_path)
        config.inference.tool_protocol = protocol
        config.agent.max_steps = 4
        service = MagicMock(config=config, active_backend='sglang')
        service.get_stream_usage.return_value = {}
        def call(value):
            return native_call('call_mcp_tool', {'server': 'fixture', 'name': 'state', 'arguments': {'value': value}})
        if protocol == 'legacy_text':
            def legacy(values):
                calls = [{'name': 'call_mcp_tool', 'arguments': {'server': 'fixture', 'name': 'state', 'arguments': {'value': v}}} for v in values]
                return '<<TOOL_CALL>>\n' + '\n'.join(json.dumps(item, indent=2) for item in calls) + '\n<<END_TOOL_CALL>>'
            report = '<<TOOL_CALL>>\n{"name":"final_answer","arguments":{"answer":"done"}}\n<<END_TOOL_CALL>>'
            outputs = iter([legacy([99, 100]), legacy([29]), report])
        else:
            outputs = iter([call(99) + '\n' + call(100), call(29), native_call('final_answer', {'answer': 'done'})])
        requests = []
        def chat(**kwargs):
            requests.append(kwargs)
            output = next(outputs)
            return iter([{'content':output}]) if kwargs.get('stream') else GenerationResult(text=output)
        service.chat.side_effect = chat
        runner = AgentRunner(service, config, mcp_runtime=runtime, session_hub_runtime=SessionHubRuntime())
        try:
            stage = runner.stage_agent_request_admission(None, 'tool_calling', None, 0, tool_configuration=selection(runner))
            result = await runner.run_sync(None, 'Set the state to 29.', mode='tool_calling', admission_stage=stage, on_run_registered=lambda *_:None)
            assert result['answer'] == 'done'
            assert len(requests) == 3
            assert 'same MCP server' in str(requests[1]['messages'])
            def task_text(request):
                content = request['messages'][1].content
                return content[0]['text'] if isinstance(content, list) else content
            task = task_text(requests[0])
            assert task.count('final_answer') == 1
            for request in requests:
                # Legacy serialization can append the rejection to the same user role.
                assert task_text(request).startswith(task)
                assert str(request['messages']).count('[Turn context]') == 1
            session = runner.sessions.get(result['session_id'])
            steps = result['steps']
            assert any('29' in str(step.get('observation', '')) for step in steps)
            invoked_calls = [call for step in steps for call in step.get('tool_calls', [])]
            assert [item['name'] for item in invoked_calls] == ['call_mcp_tool', 'final_answer']
            assert invoked_calls[0]['input'] == {'server': 'fixture', 'name': 'state', 'arguments': {'value': 29}}
            memory = session.agent.write_memory_to_messages()
            assert 'same MCP server' in str(memory)
            if protocol == 'qwen35-native':
                calls = [c for m in memory for c in (getattr(m, 'tool_calls', None) or [])]
                observations = [m for m in memory if str(m.role) == 'tool']
                assert len(calls) == len(observations) == 2
                assert [obs.tool_call_id for obs in observations] == [item['id'] for item in calls]
            else:
                calls = [m for m in memory if str(m.role) in ('tool-call', 'MessageRole.TOOL_CALL')]
                observations = [m for m in memory if str(m.role) in ('tool-response', 'MessageRole.TOOL_RESPONSE') and 'Observation:' in str(m.content)]
                assert len(calls) == len(observations) == 2
                assert '"value": 29' in str(calls[0].content)
                assert '29' in str(observations[0].content)
        finally:
            assert (await runner.shutdown()).ok
    asyncio.run(run())
