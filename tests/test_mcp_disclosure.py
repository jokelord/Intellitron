"""Behavioral checks for fixed gateways and observation-only MCP definitions."""
from dataclasses import replace
from pathlib import Path
from copy import deepcopy
import pickle

import pytest

from backend.mcp.config import parse_mcp_config
from backend.mcp.contracts import MCPServerCatalog, MCPServerDescription


def parse(raw, tmp_path):
    return parse_mcp_config(raw, project_root=tmp_path, default_cwd=tmp_path,
                            termination_grace_seconds=0.05)


def test_disclosure_defaults_do_not_require_a_server(tmp_path):
    config = parse({}, tmp_path)
    assert config.disclosure.browse_page_size == 32
    assert config.disclosure.read_tool_max_batch_size == 16
    assert config.disclosure.max_observation_bytes == 262144
    assert config.servers == ()


def test_disclosure_explicit_budgets_are_strict_and_independent(tmp_path):
    config = parse({'disclosure': {'browse_page_size': 3, 'read_tool_max_batch_size': 2,
                                    'max_observation_bytes': 4096}}, tmp_path)
    assert config.disclosure.browse_page_size == 3
    assert config.disclosure.read_tool_max_batch_size == 2
    assert config.disclosure.max_observation_bytes == 4096
    assert parse({}, tmp_path).disclosure.browse_page_size == 32


@pytest.mark.parametrize('value', [True, False, 0, -1, 1.5, '2', None])
def test_disclosure_rejects_invalid_budget_values(value, tmp_path):
    with pytest.raises(ValueError, match='mcp_config_invalid'):
        parse({'disclosure': {'browse_page_size': value}}, tmp_path)


def test_disclosure_rejects_unknown_budget_fields(tmp_path):
    with pytest.raises(ValueError, match='mcp_config_invalid'):
        parse({'disclosure': {'full_exposure': True}}, tmp_path)


def test_public_catalog_advertises_progressive_exposure_without_definitions():
    catalog = MCPServerCatalog((MCPServerDescription('fixture', True, 'revision'),))
    assert catalog.public_metadata() == [dict(name='fixture', transport='stdio', available=True,
        tool_count=0, catalog_revision='revision', exposure_mode='progressive')]


def test_deployment_config_supports_copy_and_pickle_without_mutable_environment(tmp_path):
    config = parse({'servers': [{'name': 'fixture', 'command': 'python',
                                'env': {'FIXTURE_VALUE': 'retained'}}]}, tmp_path)
    for restored in (deepcopy(config), pickle.loads(pickle.dumps(config))):
        assert restored == config
        assert restored.servers[0].launch_fingerprint == config.servers[0].launch_fingerprint
        with pytest.raises(TypeError):
            restored.servers[0].env['FIXTURE_VALUE'] = 'changed'


def test_active_app_configuration_can_be_deepcopied():
    from backend.config import get_config
    original = get_config()
    copied = deepcopy(original)
    assert copied is not original
    assert copied.mcp == original.mcp
    copied.agent.entry_agent_name = 'manager_agent'
    assert copied.agent is not original.agent


def test_missing_optional_skill_does_not_prevent_clean_deployment(tmp_path, caplog):
    config = parse({'servers': [{'name': 'fixture', 'command': 'python',
                                'skills': ['uninstalled-skill']}]}, tmp_path)
    assert config.servers[0].skills == ()
    assert 'uninstalled-skill' in caplog.text
    assert 'mcp.servers[0].skills' in caplog.text


def test_unusable_skill_associations_are_diagnosed_without_disabling_server(tmp_path, caplog):
    root = tmp_path / 'backend' / 'skills'
    for directory, name in [('installed', 'installed'), ('duplicate-a', 'duplicate'),
                            ('duplicate-b', 'duplicate')]:
        path = root / directory
        path.mkdir(parents=True)
        (path / 'SKILL.md').write_text(f'---\nname: {name}\ndescription: Fixture guidance.\n---\nFull instructions.\n')
    broken = root / 'broken'
    broken.mkdir()
    (broken / 'SKILL.md').write_text('Invalid metadata')
    config = parse({'servers': [{'name': 'fixture', 'command': 'python',
                                'skills': ['installed', 'duplicate', 'broken']}]}, tmp_path)
    assert config.servers[0].skills == ('installed',)
    assert 'duplicate' in caplog.text and 'broken' in caplog.text


def test_skill_association_does_not_change_process_launch_identity(tmp_path):
    config = parse({'servers': [{'name': 'fixture', 'command': 'python'}]}, tmp_path).servers[0]
    assert replace(config, skills=('guidance',)).launch_fingerprint == config.launch_fingerprint
    assert replace(config, args=('--version',)).launch_fingerprint != config.launch_fingerprint


@pytest.mark.parametrize('skills', ['missing', [None], ['duplicate', 'duplicate'], [' space ']])
def test_optional_assets_do_not_weaken_configuration_syntax_validation(tmp_path, skills):
    with pytest.raises(ValueError, match='mcp_config_invalid'):
        parse({'servers': [{'name': 'fixture', 'command': 'python', 'skills': skills}]}, tmp_path)


def test_cursor_scope_distinguishes_context_incarnations_even_at_recycled_addresses(monkeypatch):
    from types import SimpleNamespace
    from backend.mcp import disclosure
    monkeypatch.setattr(disclosure, 'id', lambda _: 42, raising=False)
    snapshot = SimpleNamespace(fingerprint='same frozen selection')
    common = dict(profile_name='basic_agent', snapshot=snapshot, server='fixture', grants=())
    old = SimpleNamespace(session_id='same-logical-id', mcp_cursor_nonce='old-incarnation')
    new = SimpleNamespace(session_id='same-logical-id', mcp_cursor_nonce='new-incarnation')
    assert disclosure.cursor_scope(identity=old, **common) != disclosure.cursor_scope(identity=new, **common)
    assert disclosure.cursor_scope(identity=old, **common) == disclosure.cursor_scope(identity=old, **common)


def test_skill_bindings_remain_internal_and_change_context_compatibility():
    from backend.config import get_config
    from backend.agent.tool_configuration import build_business_tool_catalog, AgentToolConfigurationRequest
    first = MCPServerCatalog((MCPServerDescription('fixture', True, 'same-schema-revision',
                                                skills=('first-skill',)),))
    second = MCPServerCatalog((replace(first.servers[0], skills=('second-skill',)),))
    assert first.public_metadata() == second.public_metadata()
    catalogs = [build_business_tool_catalog(get_config(), mcp_catalog=value) for value in (first, second)]
    snapshots = [catalog.resolve_candidate(AgentToolConfigurationRequest(
        schema_version=2, catalog_revision=catalog.catalog_revision,
        manager_agent_tools=[], basic_agent_tools=[],
        manager_agent_mcp_servers=[], basic_agent_mcp_servers=['fixture'])) for catalog in catalogs]
    assert catalogs[0].catalog_revision != catalogs[1].catalog_revision
    assert snapshots[0].fingerprint != snapshots[1].fingerprint
    assert snapshots[0].mcp_server_skills == (('fixture', ('first-skill',)),)


def test_checked_in_gateway_instructions_and_fallbacks_agree():
    from backend.config import get_config, AgentPromptsConfig
    from backend.mcp.disclosure import DEFAULT_MCP_GATEWAY_INSTRUCTIONS
    assert AgentPromptsConfig.mcp_gateway_instructions == DEFAULT_MCP_GATEWAY_INSTRUCTIONS
    assert get_config().agent_prompts.mcp_gateway_instructions == DEFAULT_MCP_GATEWAY_INSTRUCTIONS


def test_call_mcp_tool_bounds_oversized_observation_to_max_observation_bytes():
    import json
    from backend.agent.mcp_tools import _bound_call_result
    from backend.mcp.contracts import MCPToolInvocationResult

    huge = MCPToolInvocationResult(
        status='completed',
        content=({'type': 'text', 'text': 'X' * (1024 * 1024)},),
        server_name='fixture',
        tool_name='dump',
    )
    bounded = _bound_call_result(huge, 4096)
    encoded = bounded.observation.encode('utf-8')
    assert len(encoded) <= 4096
    parsed = json.loads(bounded.observation)
    assert parsed['status'] == 'completed'
    assert parsed['server'] == 'fixture'
    assert parsed['name'] == 'dump'
    assert parsed['structuredContent']['truncated'] is True
    assert parsed['structuredContent']['original_bytes'] > 1024 * 1024
    assert parsed['structuredContent']['max_observation_bytes'] == 4096

    # Small results pass through unmodified.
    small = MCPToolInvocationResult(
        status='completed',
        content=({'type': 'text', 'text': 'hello'},),
        server_name='fixture',
        tool_name='echo',
    )
    assert _bound_call_result(small, 4096) == small
