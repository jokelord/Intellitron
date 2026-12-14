from dataclasses import replace
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend.agent.tool_configuration import (
    AgentToolConfigurationError, AgentToolConfigurationRequest,
    AgentToolConfigurationSnapshot, build_business_tool_catalog,
)
from backend.config import get_config


class Catalog:
    servers = (SimpleNamespace(name='rea', available=True, revision='r1', skills=()),
               SimpleNamespace(name='offline', available=False, revision='r2', skills=()))

    def public_metadata(self):
        return [dict(name=s.name, available=s.available, catalog_revision=s.revision,
                     transport='stdio', exposure_mode='full', tool_count=0 if s.available else None)
                for s in self.servers]

    def get_server(self, name):
        return next((s for s in self.servers if s.name == name), None)

    def tools_for_servers(self, names):
        return ()

    def grants_for_servers(self, names):
        return ()


def candidate(catalog, **changes):
    return AgentToolConfigurationRequest(**dict(dict(schema_version=2,
        catalog_revision=catalog.catalog_revision, manager_agent_tools=[], basic_agent_tools=[],
        manager_agent_mcp_servers=[], basic_agent_mcp_servers=['rea']), **changes))


def test_composite_catalog_pins_explicit_server_selections_and_metadata():
    catalog = build_business_tool_catalog(get_config(), mcp_catalog=Catalog())
    snapshot = catalog.resolve_candidate(candidate(catalog))
    assert snapshot.schema_version == 2
    assert snapshot.basic_agent_mcp_servers == ('rea',)
    assert dict(snapshot.mcp_catalog_revisions) == {'rea': 'r1'}
    metadata = catalog.public_metadata()
    assert metadata['schema_version'] == metadata['tool_configuration_schema_version'] == 2
    assert metadata['catalog_revision'] == metadata['tool_catalog_revision']
    assert metadata['default_profile_mcp_servers'] == dict(manager_agent=[], basic_agent=[])
    assert snapshot.public_metadata()['basic_agent_mcp_servers'] == ['rea']
    assert catalog.resolve_candidate(None).basic_agent_mcp_servers == ()
    assert snapshot.fingerprint != catalog.resolve_candidate(candidate(catalog, basic_agent_mcp_servers=[])).fingerprint
    for names in (['offline'], ['missing'], ['rea', 'rea']):
        with pytest.raises((ValueError, AgentToolConfigurationError)):
            catalog.resolve_candidate(candidate(catalog, basic_agent_mcp_servers=names))


def test_strict_candidate_versions_and_locked_v1_identity():
    catalog = build_business_tool_catalog(get_config())
    for payload in (
        dict(schema_version=2, catalog_revision='x', manager_agent_tools=[], basic_agent_tools=[]),
        dict(schema_version=1, catalog_revision='x', manager_agent_tools=[], basic_agent_tools=[],
             manager_agent_mcp_servers=[], basic_agent_mcp_servers=[]),
    ):
        with pytest.raises(ValidationError):
            AgentToolConfigurationRequest(**payload)
    v1 = AgentToolConfigurationRequest(schema_version=1, catalog_revision=catalog.catalog_revision,
                                      manager_agent_tools=[], basic_agent_tools=[])
    assert catalog.resolve_candidate(v1).schema_version == 2
    locked = replace(catalog.resolve_candidate(v1), schema_version=1,
                     catalog_revision='old', fingerprint='original')
    old = v1.model_copy(update={'catalog_revision': 'old'})
    catalog.assert_compatible(locked, old)
    with pytest.raises(AgentToolConfigurationError, match='frozen'):
        catalog.assert_compatible(locked, candidate(catalog, basic_agent_mcp_servers=[]))


def test_capability_child_narrows_only_to_parent_mcp_grants():
    from backend.mcp import MCPServerGrant
    from backend.security.capabilities import build_session_capability, derive_child_capability, CapabilityError
    capability = build_session_capability(get_config(), session_id='a3cb3374-9416-4395-a803-d5d68cb99980', mode='tool_calling')
    first, second = MCPServerGrant('rea', 'r1', 'launch'), MCPServerGrant('other', 'r2', 'launch2')
    capability = replace(capability, mcp_server_grants=(first, second))
    child = derive_child_capability(capability, 'child-test', mcp_server_grants=(second,))
    assert child.mcp_server_grants == (second,)
    with pytest.raises(CapabilityError):
        derive_child_capability(capability, 'child-test', mcp_server_grants=(MCPServerGrant('other', 'forged', 'launch2'),))


def definition():
    from backend.mcp import MCPToolDefinition
    return MCPToolDefinition('rea', 'probe', 'Full description mentioning read_file',
        {'type': 'object', 'properties': {'optional': {'type': 'integer'}}})


def test_gateway_requires_bound_genuine_session_and_keeps_fixed_schema():
    from backend.agent.mcp_tools import MCPReadTool
    from backend.agent.local_llm_model import _tool_json_schema
    from backend.mcp.disclosure import GATEWAY_SCHEMAS
    from backend.mcp.contracts import thaw
    gateway = MCPReadTool(runtime=None, session=None, profile_name='basic_agent')
    assert _tool_json_schema(gateway) == thaw(GATEWAY_SCHEMAS[1])
    result = gateway.forward(tools=[{'server': 'rea', 'name': 'probe'}])
    assert result.status == 'failed' and result.error_code == 'mcp_capability_denied'


def test_dynamic_attributes_on_ordinary_tool_do_not_select_mcp_projection():
    from unittest.mock import MagicMock
    from backend.agent.local_llm_model import _tool_json_schema
    tool = MagicMock()
    tool.name = 'ordinary_probe'
    tool.description = 'An ordinary built-in style tool.'
    tool.inputs = {'value': {'type': 'string', 'description': 'Input value.'}}
    tool.output_type = 'string'
    assert _tool_json_schema(tool) == {
        'type': 'function', 'function': {
            'name': 'ordinary_probe', 'description': tool.description,
            'parameters': {'type': 'object', 'properties': tool.inputs, 'required': ['value']},
        },
    }


@pytest.mark.parametrize("protocol", ["legacy_text", "qwen35-native"])
def test_prompt_exposes_only_fixed_gateways_without_builtin_grants(protocol):
    from unittest.mock import MagicMock
    from backend.agent.agent_runner import AgentRunner
    from backend.mcp import MCPServerCatalog, MCPServerDescription
    catalog = MCPServerCatalog((MCPServerDescription('rea', True, 'r1', (definition(),), launch_fingerprint='launch'),))
    runtime = SimpleNamespace(catalog=catalog)
    runner = AgentRunner(MagicMock(), get_config(), mcp_runtime=runtime)
    snapshot = runner.tool_catalog.resolve_candidate(candidate(runner.tool_catalog))
    agent = runner._build_profile_agent('basic_agent', tool_snapshot=snapshot, tool_protocol_override=protocol)
    assert set(agent.tools) - {'final_answer'} == {'browse_tools', 'read_tool', 'call_mcp_tool'}
    prompt = agent.initialize_system_prompt()
    assert prompt.count("final_answer") == 1
    assert definition().description not in prompt
    assert 'mcp__rea__probe' not in prompt
    assert '"optional"' not in prompt
    assert 'call_mcp_tool' in prompt


def test_single_mcp_failed_output_retains_full_native_and_legacy_feedback():
    from unittest.mock import MagicMock
    from backend.agent.agent_runner import AgentRunner
    from backend.mcp import MCPServerCatalog, MCPServerDescription, MCPToolInvocationResult
    from smolagents.models import ChatMessage, MessageRole, ChatMessageToolCall, ChatMessageToolCallFunction
    from smolagents.memory import ActionStep
    runtime = SimpleNamespace(catalog=MCPServerCatalog((MCPServerDescription('rea', True, 'r1', (definition(),)),)))
    runner = AgentRunner(MagicMock(), get_config(), mcp_runtime=runtime)
    snapshot = runner.tool_catalog.resolve_candidate(candidate(runner.tool_catalog))
    for protocol in ('legacy_text', 'qwen35-native'):
        agent = runner._build_profile_agent('basic_agent', tool_snapshot=snapshot, tool_protocol_override=protocol)
        proxy = agent.tools['call_mcp_tool']
        proxy.preflight = lambda arguments: 'rea'
        proxy.forward = lambda **kwargs: MCPToolInvocationResult('failed', ({'type': 'text', 'text': 'complete error evidence'},), {'partial': 17}, True, 'mcp_tool_error', 'failed upstream')
        call = ChatMessageToolCall(id='call-1', type='function', function=ChatMessageToolCallFunction(name=proxy.name, arguments={'server': 'rea', 'name': 'probe', 'arguments': {}}))
        message = ChatMessage(role=MessageRole.ASSISTANT, content='', tool_calls=[call])
        step = ActionStep(step_number=1, timing=None)
        list(agent.process_tool_calls(message, step))
        assert step._tool_feedback_contains_unsuccessful_result
        assert 'complete error evidence' in step.observations
        if protocol == 'qwen35-native':
            assert step.canonical_tool_results[0].status == 'failed'
            assert '"partial":17' in step.canonical_tool_results[0].content


def test_same_server_turn_rejected_before_any_tool_executes():
    from unittest.mock import MagicMock
    from backend.agent.agent_runner import AgentRunner
    from backend.mcp import MCPServerCatalog, MCPServerDescription
    from smolagents.models import ChatMessage, MessageRole, ChatMessageToolCall, ChatMessageToolCallFunction
    from smolagents.memory import ActionStep
    runner = AgentRunner(MagicMock(), get_config(), mcp_runtime=SimpleNamespace(catalog=MCPServerCatalog((MCPServerDescription('rea', True, 'r1', (definition(),)),))))
    snapshot = runner.tool_catalog.resolve_candidate(candidate(runner.tool_catalog))
    agent = runner._build_profile_agent('basic_agent', tool_snapshot=snapshot)
    invoked = []
    agent.tools['call_mcp_tool'].forward = lambda **kwargs: invoked.append(True)
    agent.tools['call_mcp_tool'].preflight = lambda arguments: 'rea'
    calls = [ChatMessageToolCall(id=f'call-{i}', type='function', function=ChatMessageToolCallFunction(name='call_mcp_tool', arguments={'server': 'rea', 'name': 'probe', 'arguments': {}})) for i in range(2)]
    ordinary = MagicMock()
    ordinary.name = 'ordinary_probe'
    ordinary.forward.side_effect = lambda **kwargs: invoked.append('ordinary')
    agent.tools['ordinary_probe'] = ordinary
    calls.append(ChatMessageToolCall(id='ordinary', type='function', function=ChatMessageToolCallFunction(name='ordinary_probe', arguments={})))
    from smolagents.utils import AgentParsingError
    with pytest.raises(AgentParsingError, match='same MCP server'):
        list(agent.process_tool_calls(ChatMessage(role=MessageRole.ASSISTANT, content='', tool_calls=calls), ActionStep(step_number=1, timing=None)))
    assert invoked == []


def test_disposal_cancels_mcp_before_worker_barrier_then_closes():
    import asyncio
    from unittest.mock import MagicMock
    from backend.agent.agent_runner import AgentRunner
    from backend.mcp import MCPServerCatalog, CleanupReceipt
    events = []
    class Runtime:
        catalog = MCPServerCatalog()
        def cancel_scopes(self, session, scopes):
            events.append(('cancel', session, frozenset(scopes)))
            session.finish_run(next(iter(scopes)))
        async def close_context(self, session, deadline=None):
            events.append(('close', session))
            return CleanupReceipt(completed=(session.session_id,))
    runner = AgentRunner(MagicMock(), get_config(), mcp_runtime=Runtime())
    session = runner.get_or_create_session(None, 'tool_calling')
    scope = session.begin_run()
    original = session.wait_for_disposal_barrier
    def barrier(scopes):
        assert events[0] == ('cancel', session, frozenset({scope}))
        events.append(('barrier', session))
        original(scopes)
    session.wait_for_disposal_barrier = barrier
    result = asyncio.run(runner.dispose_session(session.session_id))
    assert result['status'] == 'disposed'
    assert [event[0] for event in events] == ['cancel', 'barrier', 'close']


def test_targeted_stop_cancels_only_pinned_mcp_context_scopes():
    from unittest.mock import MagicMock
    from backend.agent.agent_runner import AgentRunner
    from backend.mcp import MCPServerCatalog
    events = []
    runner = AgentRunner(MagicMock(), get_config(), mcp_runtime=SimpleNamespace(catalog=MCPServerCatalog(),
        cancel_scopes=lambda session, scopes: events.append((session, frozenset(scopes)))))
    first = runner.get_or_create_session(None, 'tool_calling')
    second = runner.get_or_create_session(None, 'tool_calling')
    scope = first.begin_run()
    other_scope = second.begin_run()
    try:
        assert runner.abort_session(first.session_id)
        assert events == [(first, frozenset({scope}))]
        assert not second.check_aborted()
    finally:
        first.finish_run(scope)
        second.finish_run(other_scope)


def test_disabled_config_metadata_never_discovers_but_lists_unavailable_servers():
    from backend.main import _active_tool_configuration_metadata
    from dataclasses import replace
    config = get_config()
    config = replace(config, agent=replace(config.agent, enabled=False),
                     mcp=SimpleNamespace(servers=(SimpleNamespace(name='rea'),)))
    metadata = _active_tool_configuration_metadata(None, config)
    assert metadata['schema_version'] == 2
    assert metadata['mcp_servers'][0]['name'] == 'rea'
    assert metadata['mcp_servers'][0]['available'] is False
    assert metadata['mcp_servers'][0]['tool_count'] is None
    assert metadata['mcp_servers'][0]['reason_code'] == 'agent_disabled'


def test_invalid_mcp_envelope_is_agent_parsing_feedback_before_batch_execution():
    from unittest.mock import MagicMock
    from backend.agent.agent_runner import AgentRunner
    from backend.mcp import MCPServerCatalog, MCPServerDescription
    from smolagents.models import ChatMessage
    from smolagents.memory import ActionStep
    from smolagents.utils import AgentParsingError
    config = get_config()
    config = replace(config, agent=replace(config.agent, entry_agent_name="basic_agent"))
    runner = AgentRunner(MagicMock(), config, mcp_runtime=SimpleNamespace(catalog=MCPServerCatalog((MCPServerDescription('rea', True, 'r1', (definition(),)),))))
    stage = runner.stage_agent_request_admission(None, 'tool_calling', None, 0,
                                                tool_configuration=candidate(runner.tool_catalog))
    session, scope = runner._begin_staged_agent_request(stage, 'tool_calling', lambda *_: None)
    agent = session.agent
    runner._bind_tool_runtime_context(agent, session.session_id, scope, session.capability)
    call = SimpleNamespace(id='invalid', function=SimpleNamespace(name='call_mcp_tool', arguments={
        'server': 'rea', 'name': 'probe', 'arguments': {'optional': 'wrong type'}}))
    try:
        with pytest.raises(AgentParsingError, match='optional'):
            list(agent.process_tool_calls(ChatMessage(role='assistant', content='', tool_calls=[call]), ActionStep(step_number=1, timing=None)))
    finally:
        session.finish_run(scope)
