import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import React from 'react';
import { createConversationTurnMessages, snapshotConversationDraft, useConversationSend, type ConversationDraft } from './use-conversation-send.ts';
import type { ConversationState } from './use-conversation-state.ts';
test('queued turn snapshots images rather than borrowing a future draft',()=>{
  const images=['first']; const draft=snapshotConversationDraft(' hello ',images); images[0]='future';
  assert.deepEqual(draft,{text:'hello',images:['first']});
});
test('common turn creation retains routing placeholder and structured Agent run identity',()=>{
  let id=0; const turn=createConversationTurnMessages({userContent:'question',chatSessionId:'chat-1',initialRouting:true,createId:()=>String(++id),createStepId:()=> 'dispatch-1',now:()=>new Date(0)});
  assert.equal(turn.userMessage.content,'question');assert.equal(turn.assistantMessage.chatResume?.sessionId,'chat-1');
  assert.deepEqual(turn.assistantMessage.agentSteps,[{id:'dispatch-1',step_type:'dispatch',dispatch_status:'running',dispatch_stage:'routing',dispatch_kind:'routing',display_slot:'before_body'}]);
  assert.equal(turn.agentRun.assistantMessageId,turn.assistantMessage.id);assert.equal(turn.agentRun.projectedAssistantMessageIds.size,0);
});

test('Clear drops queued voice messages and revokes their unconsumed replay exactly once', t => {
  const {createRenderer} = createRequire(import.meta.url)('../vision-automation/react-component-renderer.cjs');
  const released: string[] = [];
  const state = {
    setInput() {},
    releaseVoiceReplayRef: {current: (replay: {url: string}) => released.push(replay.url)},
  } as unknown as ConversationState;
  let send!: ReturnType<typeof useConversationSend>;
  function Harness() {
    send = useConversationSend({state, busy: true, isBusyNow: () => true,
      sendQueued() {assert.fail('cleared draft must never be sent');}});
    return null;
  }
  const renderer = createRenderer(React.createElement(Harness));
  t.after(() => renderer.unmount());
  renderer.act(() => send.enqueueIfBusy('spoken', [], draft => {
    draft.replay = {utteranceId: 'voice', mimeType: 'audio/wav', url: 'blob:queued'};
  }));
  assert.equal(send.messageQueue.length, 1);
  renderer.act(() => {send.clearMessageQueue(); send.clearMessageQueue();});
  assert.deepEqual(send.messageQueue, []);
  assert.deepEqual(released, ['blob:queued']);
});

test('the queue lets Vision restore metadata for the exact draft even when image bytes match', async (t) => {
  const { createRenderer } = createRequire(import.meta.url)('../vision-automation/react-component-renderer.cjs');
  const previousWindow = Object.getOwnPropertyDescriptor(globalThis, 'window');
  Object.defineProperty(globalThis, 'window', { configurable: true, value: { setTimeout, clearTimeout } });
  const state = { setInput() {} } as unknown as ConversationState;
  const localMetadata = new WeakMap<ConversationDraft, string>();
  const restored: (string | undefined)[] = [];
  let complete!: () => void;
  const drained = new Promise<void>((resolve) => { complete = resolve; });
  let send!: ReturnType<typeof useConversationSend>;
  function Harness({ busy }: { busy: boolean }) {
    send = useConversationSend({
      state,
      busy,
      isBusyNow: () => busy,
      sendQueued: (draft) => { if (draft.text === 'upload') complete(); },
      restoreImages: (_images, draft) => restored.push(draft && localMetadata.get(draft)),
    });
    return null;
  }
  const renderer = createRenderer(React.createElement(Harness, { busy: true }));
  t.after(() => {
    renderer.unmount();
    if (previousWindow) Object.defineProperty(globalThis, 'window', previousWindow);
    else Reflect.deleteProperty(globalThis, 'window');
  });
  renderer.act(() => {
    assert.equal(send.enqueueIfBusy('camera', ['same-image'], (draft) => localMetadata.set(draft, 'capture-1')), true);
    assert.equal(send.enqueueIfBusy('upload', ['same-image']), true);
  });
  renderer.update(React.createElement(Harness, { busy: false }));
  await drained;
  assert.deepEqual(restored, [undefined, undefined, 'capture-1', undefined]);
});
