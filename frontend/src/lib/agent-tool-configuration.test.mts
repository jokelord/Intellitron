import assert from 'node:assert/strict';
import test from 'node:test';
import {
  AGENT_BUSINESS_TOOL_NAMES,
  EMPTY_AGENT_TOOL_SESSION_STATE,
  buildAgentToolConfigurationCandidate,
  getAgentToolRecommendations,
  reduceAgentToolSessionState,
  resolveAgentToolDefaults,
  resolvePairedAgentSessionId,
  readAgentToolServerConfig,
  getAgentToolSessionLockState,
  getUnknownAgentToolIds,
  formatAgentToolConfigurationRejection,
  type AgentBusinessToolCatalog,
  type AgentToolConfigurationCandidate,
  type AgentToolConfigurationSnapshot,
} from './agent-tool-configuration.ts';
import { parseRequestAcceptedEvent } from './vision-automation/send-contract.ts';

const catalog: AgentBusinessToolCatalog = {
  schema_version: 1,
  catalog_revision: 'catalog-1',
  tools: AGENT_BUSINESS_TOOL_NAMES.map((name, index) => ({ name, order: index })),
  default_profile_tools: {
    manager_agent: ['read_file', 'write_file', 'edit_file', 'exec_command'],
    basic_agent: ['read_file'],
  },
};

test('cache key presence wins independently and [] remains an explicit value', () => {
  const values = resolveAgentToolDefaults(catalog, {
    managerAgentTools: [],
    basicAgentTools: ['grep', 'unknown', 'grep'],
  });
  assert.deepEqual(values.managerAgentTools, []);
  assert.deepEqual(values.basicAgentTools, ['grep']);
});

test('missing or malformed cache values use independent server defaults', () => {
  const values = resolveAgentToolDefaults(catalog, { managerAgentTools: 'bad' });
  assert.deepEqual(values.managerAgentTools, catalog.default_profile_tools.manager_agent);
  assert.deepEqual(values.basicAgentTools, catalog.default_profile_tools.basic_agent);
});

test('candidate is snake_case and normalizes catalog order without session data', () => {
  const candidate = buildAgentToolConfigurationCandidate({
    managerAgentTools: ['exec_command', 'read_file'],
    basicAgentTools: ['read_file'],
  }, catalog);
  assert.deepEqual(candidate.manager_agent_tools, ['read_file', 'exec_command']);
  assert.deepEqual(candidate.basic_agent_tools, ['read_file']);
  assert.equal('session_id' in candidate, false);
  assert.equal('locked' in candidate, false);
});

test('recommendations contain only the three approved non-blocking cases', () => {
  assert.deepEqual(getAgentToolRecommendations('basic_agent', ['read_skill']).map((item) => item.recommendedTool), ['list_skills']);
  assert.deepEqual(getAgentToolRecommendations('basic_agent', ['write_file']).map((item) => item.recommendedTool), ['read_file']);
  assert.deepEqual(getAgentToolRecommendations('basic_agent', ['edit_file']).map((item) => item.recommendedTool), ['read_file']);
});

const candidate: AgentToolConfigurationCandidate = {
  schema_version: 1,
  catalog_revision: 'catalog-1',
  manager_agent_tools: ['read_file'],
  basic_agent_tools: [],
};
const snapshot: AgentToolConfigurationSnapshot = {
  ...candidate,
  locked: true,
  fingerprint: 'fingerprint-a',
};

test('reducer locks and rejects only exact ID/request, while stale callbacks are no-ops', () => {
  const pending = reduceAgentToolSessionState(EMPTY_AGENT_TOOL_SESSION_STATE, {
    type: 'begin', sessionId: 'A', requestId: 'request-A', candidate,
  });
  const stale = reduceAgentToolSessionState(pending, {
    type: 'accept', sessionId: 'A', requestId: 'wrong', snapshot,
  });
  assert.equal(stale, pending);
  const locked = reduceAgentToolSessionState(pending, {
    type: 'accept', sessionId: 'A', requestId: 'request-A', snapshot,
  });
  assert.equal(locked.sessions.A?.kind, 'locked');
  const staleB = reduceAgentToolSessionState(locked, {
    type: 'recover', sessionId: 'B', snapshot: { ...snapshot, fingerprint: 'B' },
  });
  assert.equal(staleB, locked);
});

test('pair survives OFF/ON and allocator is not called until explicit clear', () => {
  let state = reduceAgentToolSessionState(EMPTY_AGENT_TOOL_SESSION_STATE, {
    type: 'begin', sessionId: 'A', requestId: 'request-A', candidate,
  });
  state = reduceAgentToolSessionState(state, { type: 'accept', sessionId: 'A', requestId: 'request-A', snapshot });
  let allocations = 0;
  assert.equal(resolvePairedAgentSessionId(state, () => { allocations += 1; return 'B'; }), 'A');
  assert.equal(allocations, 0);
  state = reduceAgentToolSessionState(state, { type: 'clear', sessionId: 'A' });
  assert.equal(resolvePairedAgentSessionId(state, () => { allocations += 1; return 'B'; }), 'B');
  assert.equal(allocations, 1);
});

test('accepted metadata is parsed as an immutable locked snapshot with exact session ID', () => {
  const accepted = parseRequestAcceptedEvent({
    type: 'request_accepted',
    request_id: 'request-A',
    session_id: 'A',
    tool_configuration: { ...snapshot },
  }, 'request-A');
  assert.equal(accepted?.sessionId, 'A');
  assert.equal(accepted?.toolConfiguration?.locked, true);
  assert.deepEqual(accepted?.toolConfiguration?.manager_agent_tools, ['read_file']);
});

test('pending and locked records expose distinct non-editable explanations', () => {
  const pending = { kind: 'pending' as const, sessionId: 'A', requestId: 'r', candidate };
  const locked = { kind: 'locked' as const, sessionId: 'A', snapshot };
  assert.deepEqual(getAgentToolSessionLockState(pending), { kind: 'pending', editable: false });
  assert.deepEqual(getAgentToolSessionLockState(locked), { kind: 'locked', editable: false });
  assert.equal(getAgentToolSessionLockState(null).editable, true);
});

test('unknown cached tool IDs are reported once and removed from selections', () => {
  const unknown = getUnknownAgentToolIds(catalog, { managerAgentTools: ['read_file', 'removed_tool'], basicAgentTools: ['old_tool'] });
  assert.deepEqual(unknown, ['removed_tool', 'old_tool']);
});

test('canonical agent business_tool_catalog shape wins over nested transition shape', () => {
  const parsed = readAgentToolServerConfig({
    business_tool_catalog: [{ name: 'read_file', order: 1 }],
    default_profile_tools: { manager_agent: ['read_file'], basic_agent: [] },
    tool_configuration_schema_version: 7,
    tool_catalog_revision: 'canonical-revision',
    tool_configuration: { schema_version: 1, catalog_revision: 'nested', tools: [], defaults: {} },
  });
  assert.deepEqual(parsed, {
    schema_version: 7,
    catalog_revision: 'canonical-revision',
    tools: [{ name: 'read_file', order: 1 }],
    default_profile_tools: { manager_agent: ['read_file'], basic_agent: [] },
  });
});

test('structured tool configuration errors have stable, actionable messages', () => {
  assert.match(formatAgentToolConfigurationRejection('tool_catalog_changed', 'A'), /目录已更新/);
  assert.match(formatAgentToolConfigurationRejection('tool_configuration_locked', 'A'), /session A/);
  assert.match(formatAgentToolConfigurationRejection('invalid_tool_configuration', 'A'), /无效/);
});

const mcpServers = [
  {name:'rea',transport:'stdio',available:true,tool_count:229,catalog_revision:'rea-r1',exposure_mode:'full'},
  {name:'empty',transport:'stdio',available:true,tool_count:0,catalog_revision:'empty-r1',exposure_mode:'full'},
  {name:'offline',transport:'stdio',available:false,tool_count:null,catalog_revision:'',exposure_mode:'full',reason_code:'startup_failed',reason:'Server unavailable'},
];
const v2Config = () => ({
  business_tool_catalog:catalog.tools,default_profile_tools:catalog.default_profile_tools,
  tool_configuration_schema_version:2,tool_catalog_revision:'combined',
  tool_configuration:{schema_version:2,catalog_revision:'combined',tools:catalog.tools,defaults:catalog.default_profile_tools,mcp_servers:mcpServers,default_profile_mcp_servers:{manager_agent:[],basic_agent:[]}},
});
test('v2 config reads nested MCP metadata with consistent aliases and preserves zero/unavailable distinction',()=>{
  const parsed=readAgentToolServerConfig(v2Config())!;
  assert.deepEqual(parsed.mcp_servers,mcpServers);
  assert.deepEqual(parsed.default_profile_mcp_servers,{manager_agent:[],basic_agent:[]});
  const config=v2Config();config.tool_configuration.schema_version=1;
  assert.equal(readAgentToolServerConfig(config),null);
  assert.equal(readAgentToolServerConfig({...v2Config(),tool_catalog_revision:'stale'}),null);
  assert.equal(readAgentToolServerConfig({...v2Config(),tool_configuration:{...v2Config().tool_configuration,mcp_servers:[{...mcpServers[0],tool_count:null}]}}),null);
});

test('progressive server metadata preserves server-level selection without adding gateway checkboxes',()=>{
  const input = v2Config();
  const servers = input.tool_configuration.mcp_servers.map(item => ({...item, exposure_mode:'progressive'}));
  const parsed = readAgentToolServerConfig({...input,tool_configuration:{...input.tool_configuration,mcp_servers:servers}});
  assert.ok(parsed);
  assert.equal(parsed.mcp_servers?.[0].exposure_mode,'progressive');
  const candidate = buildAgentToolConfigurationCandidate({managerAgentTools:[],basicAgentTools:[],basicAgentMcpServers:['rea']}, parsed);
  assert.deepEqual(candidate.basic_agent_mcp_servers,['rea']);
  assert.equal('mcp_disclosure_protocol' in candidate,false);
  assert.ok(!parsed.tools.some(tool => ['read_tool','browse_tools','call_mcp_tool'].includes(tool.name)));
});
test('v2 cache uses independent keys, empty defaults, YAML order and removes unavailable/removed selections',()=>{
  const parsed=readAgentToolServerConfig(v2Config())!;
  assert.deepEqual(resolveAgentToolDefaults(parsed,{}).managerAgentMcpServers,[]);
  const defaults=resolveAgentToolDefaults(parsed,{managerAgentMcpServers:[],basicAgentMcpServers:['offline','empty','rea','removed','rea']});
  assert.deepEqual(defaults.managerAgentMcpServers,[]);
  assert.deepEqual(defaults.basicAgentMcpServers,['rea','empty']);
  assert.deepEqual(resolveAgentToolDefaults(parsed,{managerAgentMcpServers:'rea',basicAgentMcpServers:[1]}).basicAgentMcpServers,[]);
  assert.deepEqual(getUnknownAgentToolIds(parsed,{managerAgentMcpServers:['offline','removed']}),['offline','removed']);
  const built=buildAgentToolConfigurationCandidate({...defaults,managerAgentTools:['read_file'],basicAgentTools:[]},parsed);
  assert.deepEqual(built,{schema_version:2,catalog_revision:'combined',manager_agent_tools:['read_file'],basic_agent_tools:[],manager_agent_mcp_servers:[],basic_agent_mcp_servers:['rea','empty']});
});
test('v2 accepted snapshot preserves MCP revisions and detached arrays; malformed mixed versions fail closed',()=>{
  const raw={schema_version:2,catalog_revision:'combined',manager_agent_tools:[],basic_agent_tools:['read_file'],manager_agent_mcp_servers:[],basic_agent_mcp_servers:['rea'],mcp_catalog_revisions:{rea:'rea-r1'},locked:true,fingerprint:'v2-lock'};
  const event={type:'request_accepted',request_id:'request-A',session_id:'A',tool_configuration:raw};
  const accepted=parseRequestAcceptedEvent(event,'request-A')!.toolConfiguration!;
  assert.deepEqual(accepted,raw);
  raw.basic_agent_mcp_servers.push('other');raw.mcp_catalog_revisions.rea='mutated';
  assert.deepEqual(accepted.basic_agent_mcp_servers,['rea']);assert.equal(accepted.mcp_catalog_revisions?.rea,'rea-r1');
  assert.throws(()=>parseRequestAcceptedEvent({...event,tool_configuration:{...raw,basic_agent_mcp_servers:undefined}},'request-A'),/invalid/);
  assert.throws(()=>parseRequestAcceptedEvent({...event,tool_configuration:{...raw,mcp_catalog_revisions:{}}},'request-A'),/invalid/);
  assert.throws(()=>parseRequestAcceptedEvent({...event,tool_configuration:{...snapshot,basic_agent_mcp_servers:[]}},'request-A'),/invalid/);
});
test('pending candidates distinguish MCP selections and own their arrays',()=>{
  const base={...candidate,schema_version:2,manager_agent_mcp_servers:[],basic_agent_mcp_servers:['rea']};
  const first=reduceAgentToolSessionState(EMPTY_AGENT_TOOL_SESSION_STATE,{type:'begin',sessionId:'A',requestId:'r',candidate:base});
  assert.deepEqual(first.sessions.A?.kind==='pending'&&first.sessions.A.candidate.basic_agent_mcp_servers,['rea']);
  const changed=reduceAgentToolSessionState(first,{type:'begin',sessionId:'A',requestId:'r',candidate:{...base,basic_agent_mcp_servers:[]}});
  assert.notEqual(changed,first);
  base.basic_agent_mcp_servers.push('other');
  assert.deepEqual(first.sessions.A?.kind==='pending'&&first.sessions.A.candidate.basic_agent_mcp_servers,['rea']);
});
