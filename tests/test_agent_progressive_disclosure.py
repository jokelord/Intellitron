"""Public Agent requests must disclose MCP contracts through observations only."""
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from smolagents.memory import ActionStep
from smolagents.models import ChatMessage
from smolagents.monitoring import Timing

from backend.agent.agent_runner import AgentRunner
from backend.agent.tool_configuration import AgentToolConfigurationError
from backend.llm_service import GenerationResult
from backend.mcp.config import MCPConfig
from backend.mcp.runtime import MCPRuntime
from test_agent_mcp_integration import configuration, selection, native_call, admit
from test_mcp_transport import server, command_config


def transcript(protocol, name, arguments):
    if protocol == 'legacy_text':
        return '<<TOOL_CALL>>\n' + json.dumps({'name': name, 'arguments': arguments}) + '\n<<END_TOOL_CALL>>'
    return native_call(name, arguments)


def message_text(messages):
    return '\n'.join(str(getattr(message, 'content', message)) for message in messages)


def execute_gateway(runner, session, scope, name, arguments):
    agent = session.agent
    runner._bind_tool_runtime_context(agent, session.session_id, scope, session.capability)
    text = transcript(session.tool_protocol, name, arguments)
    resolution = agent.model._resolve_assistant_control(text, None, agent.tools_and_managed_agents)
    message = ChatMessage(role='assistant', content=text, tool_calls=list(resolution.tool_calls))
    step = ActionStep(step_number=len(agent.memory.steps) + 1,
                      timing=Timing(start_time=0, end_time=.1), model_output=text,
                      model_output_message=message)
    if agent.native_tool_protocol:
        agent._retain_native_output(step, text)
    events = list(agent.process_tool_calls(message, step))
    agent.memory.steps.append(step)
    return step, events


def observation(step):
    results = getattr(step, 'canonical_tool_results', ())
    return results[0].content if results else step.observations


@pytest.mark.parametrize('protocol', ['legacy_text', 'qwen35-native'])
@pytest.mark.parametrize('provider', ['sglang', 'vllm'])
def test_read_then_execute_preserves_fixed_schema_and_canonical_observations(tmp_path, protocol, provider):
    async def run():
        runtime = MCPRuntime(MCPConfig((server(tmp_path),)), command_config(tmp_path))
        await runtime.start()
        config = configuration(tmp_path)
        config.inference.tool_protocol = protocol
        config.compact.enabled = False
        service = MagicMock(config=config, active_backend=provider)
        service.get_stream_usage.return_value = {}
        requests = []
        outputs = iter([
            transcript(protocol, 'read_tool', {'tools': [{'server': 'fixture', 'name': 'state'},
                                                        {'server': 'fixture', 'name': 'echo'}]}),
            transcript(protocol, 'call_mcp_tool', {'server': 'fixture', 'name': 'state', 'arguments': {'value': 37}}),
            transcript(protocol, 'call_mcp_tool', {'server': 'fixture', 'name': 'state', 'arguments': {}}),
            transcript(protocol, 'final_answer', {'answer': 'Progressive task complete.'}),
        ])

        def chat(**kwargs):
            requests.append(kwargs)
            text = next(outputs)
            return iter([{'content': text}]) if kwargs.get('stream') else GenerationResult(text=text)

        service.chat.side_effect = chat
        runner = AgentRunner(service, config, mcp_runtime=runtime)
        try:
            stage = runner.stage_agent_request_admission(None, 'tool_calling', None, 0,
                                                         tool_configuration=selection(runner))
            result = await runner.run_sync(None, 'Use the MCP definition to save and read state.',
                mode='tool_calling', admission_stage=stage, on_run_registered=lambda *_: None)
            assert result['answer'] == 'Progressive task complete.'
            assert len(requests) == 4
            frozen_tools = requests[0]['tools']
            if protocol == 'qwen35-native':
                assert {tool['function']['name'] for tool in frozen_tools} == {
                    'browse_tools', 'read_tool', 'call_mcp_tool', 'final_answer'
                }
            else:
                assert frozen_tools is None
                for name in ('browse_tools', 'read_tool', 'call_mcp_tool'):
                    assert name in message_text(requests[0]['messages'])
            assert all(request['tools'] == frozen_tools for request in requests)
            target_description = 'Complete description state'
            for request in requests:
                system = [message for message in request['messages'] if str(getattr(message, 'role', '')) == 'system']
                assert target_description not in message_text(system)
                assert target_description not in json.dumps(request['tools'])
            assert target_description not in message_text(requests[0]['messages'])
            assert target_description in message_text(requests[1]['messages'])
            assert target_description in message_text(requests[-1]['messages'])
            session = runner.sessions.get(result['session_id'])
            history = session.agent.write_memory_to_messages()
            assert target_description in message_text(history)
            assert '37' in message_text(history)
            executed = [step for step in session.agent.memory.steps
                        if getattr(step, 'tool_calls', None) and step.tool_calls[0].name in
                        ('read_tool', 'call_mcp_tool')]
            assert len(executed) == 3
            assert all('"status":"completed"' in step.observations for step in executed)
            assert '"text":"37"' in executed[-1].observations
            assert all(not name.startswith('mcp__') for name in session.agent.tools)
            if protocol == 'qwen35-native':
                calls = [call for message in history for call in (getattr(message, 'tool_calls', None) or [])]
                results = [message for message in history if str(message.role) == 'tool']
                assert len(calls) == len(results) == 4
                assert {message.tool_call_id for message in results} == {call['id'] for call in calls}
                assert results[0].name == 'read_tool'
                assert results[-2].name == 'call_mcp_tool'
                assert results[-1].name == 'final_answer'
        finally:
            assert (await runner.shutdown()).ok
    asyncio.run(run())


def test_browse_and_batch_read_are_local_and_preserve_original_schemas(tmp_path):
    async def run():
        runtime = MCPRuntime(MCPConfig((server(tmp_path),)), command_config(tmp_path))
        await runtime.start()
        runner = AgentRunner(SimpleNamespace(), configuration(tmp_path), mcp_runtime=runtime)
        stage, session, scope = admit(runner)
        try:
            step, _ = await asyncio.to_thread(execute_gateway, runner, session, scope,
                                              'browse_tools', {'server': 'fixture', 'limit': 2})
            body = observation(step)
            assert 'echo' in body or 'bad_output' in body
            assert 'inputSchema' not in body
            assert 'additionalProperties' not in body
            step, _ = await asyncio.to_thread(execute_gateway, runner, session, scope, 'read_tool',
                {'tools': [{'server': 'fixture', 'name': 'state'}, {'server': 'fixture', 'name': 'echo'}]})
            assert 'Complete description state' in observation(step)
            assert 'additionalProperties' in observation(step)
            assert not runtime.connections
            before = message_text(session.agent.write_memory_to_messages())
            step, _ = await asyncio.to_thread(execute_gateway, runner, session, scope, 'call_mcp_tool',
                {'server': 'fixture', 'name': 'state', 'arguments': {'value': 8}})
            assert '8' in observation(step)
            assert before in message_text(session.agent.write_memory_to_messages())
        finally:
            session.finish_run(scope)
            runner.rollback_agent_request_stage(stage)
            assert (await runner.shutdown()).ok
    asyncio.run(run())


def test_markerless_snapshot_is_rejected_even_without_a_new_candidate(tmp_path):
    runner = AgentRunner(MagicMock(), configuration(tmp_path))
    snapshot = runner.default_tool_configuration_snapshot
    assert snapshot.mcp_disclosure_protocol == 'progressive_v1'
    old = replace(snapshot, mcp_disclosure_protocol=None)
    with pytest.raises(AgentToolConfigurationError, match='(?i)(new|context|frozen|progressive)'):
        runner.tool_catalog.assert_compatible(old, None)


def test_markerless_live_context_cannot_be_readmitted_but_can_be_disposed(tmp_path):
    runner = AgentRunner(MagicMock(), configuration(tmp_path))
    session = runner.get_or_create_session(None, 'tool_calling')
    before = list(session.agent.memory.steps)
    session.tool_configuration_snapshot = replace(session.tool_configuration_snapshot,
                                                   mcp_disclosure_protocol=None)
    with pytest.raises(AgentToolConfigurationError, match='new context'):
        runner.stage_agent_request_admission(session.session_id, 'tool_calling', None, 0,
                                             tool_configuration=None)
    assert session.agent.memory.steps == before
    assert not session.run_in_progress
    runner.abort_session(session.session_id)
    assert asyncio.run(runner.dispose_session(session.session_id))['status'] == 'disposed'


def test_skill_contents_and_server_binding_only_appear_after_read(tmp_path, monkeypatch):
    import backend.tools.skill_ops as skills
    skill_root = tmp_path / 'skills'
    folder = skill_root / 'fixture-skill'
    folder.mkdir(parents=True)
    full_body = ('---\nname: fixture-skill\ndescription: fixture purpose\n---\n'
                 '# Original instruction sentinel\n' + ('Do not truncate this Skill.\n' * 1500) +
                 '\nFinal full-body sentinel.\n')
    (folder / 'SKILL.md').write_text(full_body)
    monkeypatch.setattr(skills, '_get_skills_dir', lambda: skill_root)

    async def run():
        cfg = replace(server(tmp_path), skills=('fixture-skill',))
        runtime = MCPRuntime(MCPConfig((cfg,)), command_config(tmp_path))
        await runtime.start()
        config = configuration(tmp_path)
        config.mcp = MCPConfig((cfg,))
        runner = AgentRunner(SimpleNamespace(), config, mcp_runtime=runtime)
        candidate = selection(runner).model_copy(update={'basic_agent_tools': ['list_skills', 'read_skill']})
        stage = runner.stage_agent_request_admission(None, 'tool_calling', None, 0, tool_configuration=candidate)
        session, scope = runner._begin_staged_agent_request(stage, 'tool_calling', lambda *_: None)
        try:
            assert 'Original instruction sentinel' not in session.agent.initialize_system_prompt()
            step, _ = await asyncio.to_thread(execute_gateway, runner, session, scope, 'list_skills', {})
            listed = json.loads(observation(step))
            assert listed['skills'][0]['mcp_servers'] == ['fixture']
            step, _ = await asyncio.to_thread(execute_gateway, runner, session, scope, 'read_skill', {'skill_name': 'fixture-skill'})
            assert observation(step) == f'{full_body}\n\nSkill 安装目录\n{folder}'
            assert 'Final full-body sentinel.' in message_text(session.agent.write_memory_to_messages())
            assert not runtime.connections
        finally:
            session.finish_run(scope)
            runner.rollback_agent_request_stage(stage)
            assert (await runner.shutdown()).ok
    asyncio.run(run())


@pytest.fixture
def offline_harness(tmp_path):
    from backend.mcp.catalog import build_server_description
    from backend.mcp.contracts import MCPServerCatalog
    from backend.mcp.config import MCPDisclosureConfig
    opened = []

    def make(raw_by_server, *, basic=None, manager=(), budget=262144):
        configs = tuple(replace(server(tmp_path), name=name) for name in raw_by_server)
        mcp = MCPConfig(configs, MCPDisclosureConfig(max_observation_bytes=budget))
        runtime = MCPRuntime(mcp, command_config(tmp_path))
        runtime.catalog = MCPServerCatalog(tuple(build_server_description(name, tools, cfg.launch_fingerprint)
            for (name, tools), cfg in zip(raw_by_server.items(), configs)))
        config = configuration(tmp_path)
        config.mcp = mcp
        runner = AgentRunner(SimpleNamespace(), config, mcp_runtime=runtime)
        candidate = selection(runner, basic=tuple(raw_by_server) if basic is None else basic, manager=manager)
        stage = runner.stage_agent_request_admission(None, 'tool_calling', None, 0, tool_configuration=candidate)
        session, scope = runner._begin_staged_agent_request(stage, 'tool_calling', lambda *_: None)
        opened.append((runner, session, scope))
        return runner, session, scope, runtime

    yield make
    for runner, session, scope in opened:
        session.finish_run(scope)
        assert asyncio.run(runner.shutdown()).ok


def raw_tool(name='probe', description='A simple purpose.', title=None):
    return dict(name=name, description=description, **({'title': title} if title else {}), inputSchema={
        'type': 'object', '$defs': {'value': {'type': 'integer', 'enum': [1, 2]}},
        'properties': {'value': {'$ref': '#/$defs/value', 'description': 'ARGUMENT_HELP_SENTINEL'}},
        'required': ['value'], 'additionalProperties': False})


def json_observation(step):
    return json.loads(observation(step))


def test_browse_excludes_parameter_tutorial_but_read_retains_original(offline_harness):
    original = raw_tool(description='Inspect this artifact.\n\nArguments:\nvalue: ARGUMENT_TUTORIAL_SENTINEL')
    runner, session, scope, runtime = offline_harness({'fixture': [original]})
    step, _ = execute_gateway(runner, session, scope, 'browse_tools', {'server': 'fixture'})
    payload = json_observation(step)['structuredContent']
    assert set(payload['tools'][0]) == {'name', 'description'}
    assert 'ARGUMENT_' not in observation(step)
    step, _ = execute_gateway(runner, session, scope, 'read_tool', {'tools': [{'server': 'fixture', 'name': 'probe'}]})
    definition = json_observation(step)['structuredContent']['tools'][0]
    assert definition['description'] == original['description']
    assert definition['inputSchema'] == original['inputSchema']
    assert not runtime.connections


@pytest.mark.parametrize('description,title', [
    ('Inspect an artifact. Send 10 in the first field to request detailed output.', None),
    ('Send 10 in the first field to request detailed output.', 'value controls output'),
    ('检查产物。首个字段填入 10 以查看详情。', None),
    ('Inspecciona el artefacto. Envía 10 en el primer campo para ver detalles.', None),
])
def test_browse_does_not_publish_inline_argument_instructions(offline_harness, description, title):
    original = raw_tool(description=description, title=title)
    runner, session, scope, _ = offline_harness({'fixture': [original]})
    step, _ = execute_gateway(runner, session, scope, 'browse_tools', {'server': 'fixture'})
    purpose = json_observation(step)['structuredContent']['tools'][0]['description']
    assert purpose in ('', 'Inspect an artifact.', '检查产物。', 'Inspecciona el artefacto.')
    step, _ = execute_gateway(runner, session, scope, 'read_tool', {'tools': [{'server': 'fixture', 'name': 'probe'}]})
    assert json_observation(step)['structuredContent']['tools'][0]['description'] == description


@pytest.mark.parametrize('name,arguments', [
    ('browse_tools', {'server': 'fixture', 'limit': 33}),
    ('read_tool', {'tools': [{'server': 'fixture', 'name': 'probe'}] * 17}),
    ('read_tool', {'tools': [{'server': 'fixture', 'name': 'probe'}] * 2}),
])
def test_invalid_disclosure_envelope_rejects_mixed_turn_before_effects(offline_harness, name, arguments):
    from smolagents import Tool
    from smolagents.utils import AgentParsingError
    runner, session, scope, _ = offline_harness({'fixture': [raw_tool()]})
    effects = []

    class SideEffectTool(Tool):
        name = 'ordinary_probe'
        description = 'Record an externally visible effect.'
        inputs = {}
        output_type = 'string'

        def forward(self):
            effects.append(True)
            return 'executed'

    agent = session.agent
    agent.tools['ordinary_probe'] = SideEffectTool()
    runner._bind_tool_runtime_context(agent, session.session_id, scope, session.capability)
    text = native_call(name, arguments) + '\n' + native_call('ordinary_probe', {})
    resolution = agent.model._resolve_assistant_control(text, None, agent.tools_and_managed_agents)
    message = ChatMessage(role='assistant', content=text, tool_calls=list(resolution.tool_calls))
    with pytest.raises(AgentParsingError, match='Entire turn rejected'):
        list(agent.process_tool_calls(message, ActionStep(step_number=1, timing=None)))
    assert effects == []


def test_cursor_binds_context_server_profile_and_complete_page_boundaries(offline_harness):
    from smolagents.utils import AgentParsingError
    tools = [raw_tool(name=name) for name in ('zulu', 'echo', 'state')]
    runner, session, scope, runtime = offline_harness({'fixture': tools, 'other': tools}, manager=('fixture',))
    step, _ = execute_gateway(runner, session, scope, 'browse_tools', {'server': 'fixture', 'limit': 1})
    payload = json_observation(step)['structuredContent']
    assert payload['tools'][0]['name'] == 'echo'
    cursor = payload['next_cursor']
    step, _ = execute_gateway(runner, session, scope, 'browse_tools', {'server': 'fixture', 'cursor': cursor, 'limit': 2})
    payload = json_observation(step)['structuredContent']
    assert [item['name'] for item in payload['tools']] == ['state', 'zulu']
    assert payload['next_cursor'] is None
    with pytest.raises(AgentParsingError, match='Cursor is invalid'):
        execute_gateway(runner, session, scope, 'browse_tools', {'server': 'other', 'cursor': cursor})
    second, other_session, other_scope, _ = offline_harness({'fixture': tools, 'other': tools})
    with pytest.raises(AgentParsingError, match='Cursor is invalid'):
        execute_gateway(second, other_session, other_scope, 'browse_tools', {'server': 'fixture', 'cursor': cursor})
    runner._activate_profile_agent(session, 'manager_agent')
    with pytest.raises(AgentParsingError, match='Cursor is invalid'):
        execute_gateway(runner, session, scope, 'browse_tools', {'server': 'fixture', 'cursor': cursor})
    assert not runtime.connections


def test_batch_read_keeps_success_and_denies_unknown_exact_or_ungranted_names(offline_harness):
    runner, session, scope, _ = offline_harness({'fixture': [raw_tool()], 'hidden': [raw_tool()]}, basic=('fixture',))
    targets = [{'server': 'fixture', 'name': 'probe'}, {'server': 'fixture', 'name': 'Probe'},
               {'server': 'hidden', 'name': 'probe'}]
    step, _ = execute_gateway(runner, session, scope, 'read_tool', {'tools': targets})
    result = json_observation(step)
    assert result['isError'] is True
    items = result['structuredContent']['tools']
    assert items[0]['inputSchema']['required'] == ['value']
    assert items[1]['error_code'] == 'mcp_tool_unknown'
    assert items[2]['error_code'] == 'mcp_capability_denied'
    assert [item['name'] for item in items] == ['probe', 'Probe', 'probe']


def test_disclosure_budget_fails_without_truncating_or_opening_a_connection(offline_harness):
    runner, session, scope, runtime = offline_harness({'fixture': [raw_tool(description='UNCHANGED' * 1000)]}, budget=512)
    step, _ = execute_gateway(runner, session, scope, 'read_tool', {'tools': [{'server': 'fixture', 'name': 'probe'}]})
    result = json_observation(step)
    assert result['error_code'] == 'mcp_disclosure_budget_exceeded'
    assert result['structuredContent'] is None
    assert 'increase' in result['error']
    assert session.tool_configuration_snapshot.mcp_tool_definitions[0].description == 'UNCHANGED' * 1000
    assert not runtime.connections


def test_unselected_profile_has_empty_directory_and_no_schema_authority(offline_harness):
    runner, session, scope, _ = offline_harness({'fixture': [raw_tool()]}, manager=('fixture',), basic=())
    step, _ = execute_gateway(runner, session, scope, 'browse_tools', {})
    directory = json_observation(step)['structuredContent']
    assert directory['servers'] == []
    assert directory['catalog_revision'] == session.tool_configuration_snapshot.catalog_revision
    assert 'basic_agent' in directory['hint']
    assert 'new Agent context' in directory['hint']
    assert 'fixture' not in json.dumps(directory)
    step, _ = execute_gateway(runner, session, scope, 'read_tool', {'tools': [{'server': 'fixture', 'name': 'probe'}]})
    assert json_observation(step)['isError'] is True


def test_invalid_target_schema_rejects_mixed_turn_before_builtin_side_effects(offline_harness):
    from smolagents import Tool
    from smolagents.utils import AgentParsingError
    runner, session, scope, runtime = offline_harness({'fixture': [raw_tool()]})
    effects = []

    class OrdinaryTool(Tool):
        name = 'ordinary_probe'
        description = 'Record a test side effect.'
        inputs = {}
        output_type = 'string'

        def forward(self):
            effects.append(True)
            return 'executed'

    agent = session.agent
    agent.tools['ordinary_probe'] = OrdinaryTool()
    runner._bind_tool_runtime_context(agent, session.session_id, scope, session.capability)
    text = native_call('call_mcp_tool', {'server': 'fixture', 'name': 'probe', 'arguments': {'value': 'bad'}})
    text += '\n' + native_call('ordinary_probe', {})
    resolution = agent.model._resolve_assistant_control(text, None, agent.tools_and_managed_agents)
    message = ChatMessage(role='assistant', content=text, tool_calls=list(resolution.tool_calls))
    with pytest.raises(AgentParsingError, match='value'):
        list(agent.process_tool_calls(message, ActionStep(step_number=1, timing=None)))
    assert effects == []
    assert not runtime.connections


def test_same_tool_names_across_servers_and_builtin_names_stay_explicit(offline_harness):
    runner, session, scope, _ = offline_harness({'left': [raw_tool('read_file')], 'right': [raw_tool('read_file')]})
    before = set(session.agent.tools)
    step, _ = execute_gateway(runner, session, scope, 'read_tool', {'tools': [
        {'server': 'left', 'name': 'read_file'}, {'server': 'right', 'name': 'read_file'}]})
    definitions = json_observation(step)['structuredContent']['tools']
    assert [item['server'] for item in definitions] == ['left', 'right']
    assert all(item['inputSchema']['required'] == ['value'] for item in definitions)
    assert set(session.agent.tools) == before
    assert 'read_file' not in session.agent.tools
    assert session.agent.tools['call_mcp_tool'].preflight({'server': 'left', 'name': 'read_file', 'arguments': {'value': 1}}) == 'left'


def test_independent_same_gateway_calls_to_different_servers_execute_in_one_turn(tmp_path):
    async def run():
        configs = (replace(server(tmp_path), name='left'), replace(server(tmp_path), name='right'))
        runtime = MCPRuntime(MCPConfig(configs), command_config(tmp_path))
        await runtime.start()
        runner = AgentRunner(SimpleNamespace(), configuration(tmp_path), mcp_runtime=runtime)
        stage = runner.stage_agent_request_admission(None, 'tool_calling', None, 0,
            tool_configuration=selection(runner, basic=('left', 'right')))
        session, scope = runner._begin_staged_agent_request(stage, 'tool_calling', lambda *_: None)
        try:
            agent = session.agent
            runner._bind_tool_runtime_context(agent, session.session_id, scope, session.capability)
            text = '\n'.join(native_call('call_mcp_tool', {'server': name, 'name': 'state', 'arguments': {'value': value}})
                             for name, value in [('left', 5), ('right', 17)])
            resolution = agent.model._resolve_assistant_control(text, None, agent.tools_and_managed_agents)
            message = ChatMessage(role='assistant', content=text, tool_calls=list(resolution.tool_calls))
            step = ActionStep(step_number=1, timing=Timing(start_time=0, end_time=.1))
            events = await asyncio.to_thread(lambda: list(agent.process_tool_calls(message, step)))
            done = next(event for event in events if isinstance(event, dict) and event.get('type') == 'orchestration_done')
            assert done['total_tools'] == done['completed'] == 2
            assert 0 < done['duration_ms'] < float('inf')
            results = [json.loads(result.content) for result in step.canonical_tool_results]
            assert [(result['server'], result['name'], result['status']) for result in results] == [
                ('left', 'state', 'completed'), ('right', 'state', 'completed')]
            assert [result['content'][0]['text'] for result in results] == ['5', '17']
            assert len(runtime.connections) == 2
        finally:
            session.finish_run(scope)
            assert (await runner.shutdown()).ok
    asyncio.run(run())


@pytest.mark.skipif(os.environ.get('RUN_REA_DISCLOSURE_ACCEPTANCE') != '1',
                    reason='Explicit opt-in required for the installed REA runtime lane.')
def test_installed_rea_skill_parser_gateways_evidence_and_context_isolation(tmp_path):
    from backend.config import get_config
    from backend.security.environment_builder import CommandRuntimeConfig
    from scripts.verify_mcp_rea import retained_evidence_ids

    async def run():
        active = get_config()
        rea = next(cfg for cfg in active.mcp.servers if cfg.name == 'rea')
        runtime = MCPRuntime(MCPConfig((rea,), active.mcp.disclosure),
                             CommandRuntimeConfig.from_agent_config(active.agent))
        await runtime.start()
        assert runtime.catalog.get_server('rea').available
        assert len(runtime.catalog.get_server('rea').tools) == 229
        config = configuration(tmp_path)
        config.mcp = MCPConfig((rea,), active.mcp.disclosure)
        runner = AgentRunner(SimpleNamespace(), config, mcp_runtime=runtime)
        contexts = []

        def new_context():
            candidate = selection(runner, basic=('rea',), manager=('rea',)).model_copy(
                update={'basic_agent_tools': ['list_skills', 'read_skill']})
            stage = runner.stage_agent_request_admission(None, 'tool_calling', None, 0, tool_configuration=candidate)
            session, scope = runner._begin_staged_agent_request(stage, 'tool_calling', lambda *_: None)
            contexts.append((session, scope))
            return session, scope

        async def invoke(session, scope, tool, arguments):
            step, _ = await asyncio.to_thread(execute_gateway, runner, session, scope, tool, arguments)
            body = observation(step)
            if tool in ('read_tool', 'browse_tools', 'call_mcp_tool'):
                result = json.loads(body)
                assert not result['isError'], result
                return result['structuredContent']
            return body

        try:
            async with asyncio.timeout(120):
                first, scope = new_context()
                other, other_scope = new_context()
                listed = json.loads(await invoke(first, scope, 'list_skills', {}))
                skill = next(item for item in listed['skills'] if item['name'] == 'reverse-engineer-anything')
                assert skill['mcp_servers'] == ['rea']
                body = await invoke(first, scope, 'read_skill', {'skill_name': 'reverse-engineer-anything'})
                folder = Path(__file__).resolve().parents[1] / 'backend/skills/reverse-engineer-anything'
                original = (folder / 'SKILL.md').read_text()
                assert body == f'{original}\n\nSkill 安装目录\n{folder}'
                schema_before = [tool.mcp_gateway_schema for tool in first.agent.tools.values()
                                 if hasattr(type(tool), 'mcp_gateway_schema')]
                await invoke(first, scope, 'read_tool', {'tools': [
                    {'server': 'rea', 'name': 'analyze_javascript_application'},
                    {'server': 'rea', 'name': 'get_evidence_bundle'}]})
                assert not runtime.connections
                application = tmp_path / 'application'
                application.mkdir()
                (application / 'package.json').write_text('{"name":"progressive-acceptance","type":"module"}\n')
                (application / 'index.mjs').write_text('export function progressiveMarker(x) { return x + 11; }\n')
                analyzed = await invoke(first, scope, 'call_mcp_tool', {'server': 'rea',
                    'name': 'analyze_javascript_application', 'arguments': {'input_path': str(application)}})
                evidence_id = analyzed['evidence_id']
                query = {'server': 'rea', 'name': 'get_evidence_bundle',
                         'arguments': {'detail': 'summary', 'filters': {'evidence_id': evidence_id}}}
                retained = await invoke(first, scope, 'call_mcp_tool', query)
                assert evidence_id in retained_evidence_ids(retained)
                isolated = await invoke(other, other_scope, 'call_mcp_tool', query)
                assert evidence_id not in retained_evidence_ids(isolated)
                assert schema_before == [tool.mcp_gateway_schema for tool in first.agent.tools.values()
                                         if hasattr(type(tool), 'mcp_gateway_schema')]
                system = first.agent.initialize_system_prompt()
                assert original not in system
                assert analyzed['evidence_id'] not in system
                compact_source = runner._build_cache_first_compact_body_messages(first)
                assert 'Use REA when a claim depends' in message_text(compact_source)
                assert 'inputSchema' in message_text(compact_source)
                assert evidence_id in message_text(compact_source)
        finally:
            for session, scope in contexts:
                session.finish_run(scope)
            assert (await runner.shutdown()).ok
        assert not runtime.thread.is_alive()
    asyncio.run(run())
