import assert from 'node:assert/strict';
import test from 'node:test';
import {routeHarness} from './conversation-route-test-helpers.mts';

const started = (id:string) => ({kind:'compact_started',summary_message_id:id,trigger:'manual'});
const completed = (id:string,text:string) => ({kind:'compact_completed',summary_message_id:id,text,partial:false});

for (const pageMode of ['text','vision'] as const) {
  for (const agentMode of [false,true]) {
    const label = `${pageMode} ${agentMode ? 'Agent' : 'Chat'}`;
    test(`${label} manual Compact excludes keyboard sends and a second Compact`, async t => {
      const h = routeHarness(t,pageMode,agentMode);
      await h.settle();
      await h.submit('Original task');
      await h.submitKeyboard('/compact');
      const request = h.calls.find(call => call.path === '/v1/compact/run');
      assert.ok(request);
      assert.deepEqual(request.body.messages[0], {role:'system',content:'Route system'});
      if (!agentMode) {
        assert.equal(h.calls[0].body.enable_local_memory, false);
        assert.equal(request.body.messages[1].metadata.chat_turn_ref, `chat:${h.calls[0].body.session_id}:1:user`);
        assert.equal(request.body.messages[1].content, 'Original task');
      }
      h.emitCompact(0,started('compact-first'));
      await h.settle();

      await h.submitKeyboard('Overlapping ordinary turn');
      await h.submitKeyboard('/compact');
      assert.equal(h.calls.length,2,'Only the first inference and first Compact may be submitted');
      assert.ok(request.signal,'Manual Compact has its own cancellable transport');
      assert.equal(h.renderer.findAll((node:any) => node.props.title === '停止').length,0);

      h.emitCompact(0,started('compact-first'));
      h.emitCompact(0,completed('compact-first','Committed summary'));
      h.closeCompact(0);
      await h.settle();
      assert.equal(h.text().split('Committed summary').length - 1,1);
      await h.submit('After compaction');
      assert.equal(h.calls.length,3);
    });
  }

  test(`${pageMode} manual Compact EOF without completion preserves the source history`, async t => {
    const h = routeHarness(t,pageMode,false);
    await h.settle();
    await h.submit('Retained task');
    await h.submitKeyboard('/compact');
    h.emitCompact(0,started('compact-incomplete'));
    h.emitCompact(0,{kind:'compact_delta',summary_message_id:'compact-incomplete',text:'Provisional summary',partial:true});
    await h.settle();
    assert.match(h.text(),/Provisional summary/);
    h.closeCompact(0);
    await h.settle();

    assert.doesNotMatch(h.text(),/Provisional summary/);
    await h.submitKeyboard('/compact');
    const second = h.calls.filter(call => call.path === '/v1/compact/run')[1];
    assert.ok(second);
    assert.ok(second.body.messages.some((message:any) => message.content === 'Retained task' && !message.metadata?.pre_compact));
    assert.ok(second.body.messages.every((message:any) => !message.metadata?.compact_summary));
    h.closeCompact(1);
  });

  test(`${pageMode} Clear retires manual Compact before a stale start reaches the replacement context`, async t => {
    const h = routeHarness(t,pageMode,false);
    await h.settle();
    await h.submit('Old task');
    await h.submitKeyboard('/compact');
    const request = h.calls.find(call => call.path === '/v1/compact/run');
    assert.ok(request);
    h.renderer.click(h.renderer.findOne((node:any) => node.props['aria-label'] === '清空对话'));
    await h.settle();
    await h.submit('Replacement task');
    h.emitCompact(0,started('compact-stale'));
    h.emitCompact(0,completed('compact-stale','Stale summary'));
    h.closeCompact(0);
    await h.settle();

    assert.doesNotMatch(h.text(),/Old task|Stale summary/);
    assert.match(h.text(),/Replacement task/);
    assert.equal(request.signal?.aborted,true);
  });
}

test('Text mode switch removes the old provisional Compact summary', async t => {
  const h = routeHarness(t,'text',false);
  await h.settle();
  await h.submit('Text before mode switch');
  await h.submitKeyboard('/compact');
  const request = h.calls.find(call => call.path === '/v1/compact/run');
  assert.ok(request);
  h.emitCompact(0,started('compact-old-mode'));
  h.emitCompact(0,{kind:'compact_delta',summary_message_id:'compact-old-mode',text:'Old mode draft',partial:true});
  await h.settle();
  assert.match(h.text(),/Old mode draft/);

  await h.changeMode();
  h.emitCompact(0,completed('compact-old-mode','Old mode completion'));
  h.closeCompact(0);
  await h.settle();

  assert.equal(request.signal?.aborted,true);
  assert.doesNotMatch(h.text(),/Old mode draft|Old mode completion/);
  assert.match(h.text(),/Text before mode switch/);
});

test('Vision unmount aborts its standalone Compact transport', async t => {
  const h = routeHarness(t,'vision',true);
  await h.settle();
  await h.submit('Vision Agent task');
  await h.submitKeyboard('/compact');
  const request = h.calls.find(call => call.path === '/v1/compact/run');
  assert.ok(request);

  h.unmount();
  h.emitCompact(0,started('compact-after-unmount'));
  h.closeCompact(0);
  await h.settle();

  assert.equal(request.signal?.aborted,true);
});

for (const pageMode of ['text', 'vision'] as const) {
  test(`${pageMode} manual Compact failure removes provisional summary and displays an explicit error notice`, async t => {
    const h = routeHarness(t, pageMode, false);
    await h.settle();
    await h.submit('Task before failed compact');
    await h.submitKeyboard('/compact');
    h.emitCompact(0, started('compact-fail-1'));
    h.emitCompact(0, { kind: 'compact_delta', summary_message_id: 'compact-fail-1', text: 'Temporary draft', partial: true });
    await h.settle();
    assert.match(h.text(), /Temporary draft/);

    h.emitCompact(0, {
      kind: 'compact_failed',
      summary_message_id: 'compact-fail-1',
      metadata: { reason: 'summary_validation_failed', error: 'Model output invalid' },
    });
    h.closeCompact(0);
    await h.settle();

    assert.doesNotMatch(h.text(), /Temporary draft/);
    assert.match(h.text(), /压缩失败：Model output invalid/);
    assert.match(h.text(), /Task before failed compact/);
  });
}
