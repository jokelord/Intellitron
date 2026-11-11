import assert from 'node:assert/strict';
import test from 'node:test';
import {getAgentToolDisplayName} from './mcp-tool-display.ts';

test('gateway cards name the actual target without changing invocation identity', () => {
  assert.equal(getAgentToolDisplayName('call_mcp_tool', {server:'rea',name:'open_binary',arguments:{}}), 'rea/open_binary');
  assert.equal(getAgentToolDisplayName('call_mcp_tool', JSON.stringify({server:'other',name:'read_file',arguments:{}})), 'other/read_file');
  assert.equal(getAgentToolDisplayName('read_file', {server:'fake',name:'target'}), 'read_file');
});

test('observation-only cards use existing attribution and preserve ordinary output', () => {
  assert.equal(getAgentToolDisplayName(undefined, undefined, JSON.stringify({server:'rea',name:'get_evidence_bundle',structuredContent:{}})), 'rea/get_evidence_bundle');
  assert.equal(getAgentToolDisplayName('call_mcp_tool', undefined, {server:'rea',name:'binary_session'}), 'rea/binary_session');
  assert.equal(getAgentToolDisplayName('call_mcp_tool', undefined, '{invalid'), 'call_mcp_tool');
  assert.equal(getAgentToolDisplayName(undefined, undefined, 'ordinary observation'), undefined);
  assert.equal(getAgentToolDisplayName('exec_command', undefined, {server:'fake',name:'target'}), 'exec_command');
});

test('gateway arguments take priority over response-provided target strings', () => {
  assert.equal(getAgentToolDisplayName('call_mcp_tool', {server:'allowed',name:'state'}, {server:'other',name:'mismatch'}), 'allowed/state');
});
