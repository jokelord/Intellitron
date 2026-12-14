import assert from 'node:assert/strict';
import test, {type TestContext} from 'node:test';
import {routeHarness} from './conversation-route-test-helpers.mts';

async function startVoice(t: TestContext, page: 'text'|'vision', agent: boolean) {
  const h = routeHarness(t, page, agent, page, {voiceEnabled: true});
  await h.settle();
  class Node {
    connect(next: unknown) {return next;}
    disconnect() {}
  }
  class Context {
    sampleRate = 16000;
    destination = new Node();
    get audioWorklet() {return {addModule: async () => {}};}
    createMediaStreamSource() {return new Node();}
    createGain() {return Object.assign(new Node(), {gain: {value: 1}});}
    async resume() {}
    async close() {}
  }
  class Worklet extends Node {
    port = {close() {}, postMessage() {}};
  }
  let socket!: Socket;
  class Socket extends EventTarget {
    static OPEN = 1;
    readyState = 1;
    onopen?: () => void;
    onmessage?: (event: {data: string}) => void;
    constructor() {super(); socket = this;}
    send(payload: string) {
      if (JSON.parse(payload).type === 'abort') queueMicrotask(() => this.close());
    }
    event(value: unknown) {this.onmessage?.({data: JSON.stringify(value)});}
    close() {this.readyState = 3; this.dispatchEvent(new Event('close'));}
  }
  Object.assign(window, {AudioContext: Context, AudioWorkletNode: Worklet, isSecureContext: true});
  for (const [key, value] of Object.entries({AudioWorkletNode: Worklet, WebSocket: Socket})) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, {value, configurable: true});
    t.after(() => {
      if (previous) Object.defineProperty(globalThis, key, previous);
      else Reflect.deleteProperty(globalThis, key);
    });
  }
  t.mock.method(navigator.mediaDevices, 'getUserMedia', async () => ({getTracks: () => [{stop() {}}]}));
  const button = (label: string) => h.renderer.findOne((node: any) =>
    node.type === 'button' && node.props['aria-label'] === label);
  h.renderer.click(button('语音输入'));
  await h.settle();
  assert.ok(socket, h.text());
  h.renderer.act(() => {
    socket.onopen?.();
    socket.event({type:'ready', session_id:'voice', protocol_version:1, state:'buffering'});
  });
  const transcript = async () => {
    h.renderer.act(() => {
      socket.event({type:'transcribing'});
      socket.event({type:'transcript', text:'Spoken prompt'});
      socket.event({type:'state_changed', state:'buffering'});
    });
    await h.settle();
  };
  const turns = () => h.calls.filter(c => c.path === (agent ? '/v1/agent/chat' : '/v1/chat/completions'));
  return {...h, transcript, turns, button};
}

for (const agent of [false, true]) {
  for (const page of ['text','vision'] as const) {
    test(`${page} ${agent ? 'Agent' : 'Chat'} consumes one accepted transcript and resumes after completion`, async t => {
      const h = await startVoice(t, page, agent);
      h.holdResponses();
      await h.transcript();
      assert.equal(h.turns().length, 1);
      assert.equal(h.accepted.length, 1);
      assert.doesNotMatch(h.text(), /Listening - pre-trigger active|Pending transcript/);
      h.finishHeld(0, 'Answer');
      await h.settle();
      assert.match(h.text(), /Listening - pre-trigger active/);
      assert.equal(h.text().split('Spoken prompt').length - 1, 1);
    });
  }

  test(`Vision ${agent ? 'Agent' : 'Chat'} preserves a refused transcript during upload for manual retry`, async t => {
    const h = await startVoice(t, 'vision', agent);
    const fetch = globalThis.fetch;
    let finish!: (response: Response) => void;
    t.mock.method(globalThis, 'fetch', (input: RequestInfo | URL, init?: RequestInit) =>
      String(input).endsWith('/process-image-binary')
        ? new Promise<Response>(resolve => {finish = resolve;})
        : fetch(input, init));
    h.renderer.click(h.button('展开输入操作'));
    const picker = h.renderer.findOne((node: any) => node.type === 'input' && node.props.type === 'file');
    h.renderer.act(() => picker.props.onChange({target: {files: [new File(['test'], 'test.jpg', {type:'image/jpeg'})]}}));
    await h.settle();
    assert.ok(finish);
    await h.transcript();
    assert.equal(h.turns().length, 0);
    assert.match(h.text(), /Spoken prompt/);
    const image = 'data:image/jpeg;base64,c2FtcGxl';
    finish(Response.json({image}));
    await h.settle();
    assert.equal(h.turns().length, 0);
    h.renderer.click(h.button('发送'));
    await h.settle();
    assert.equal(h.turns().length, 1);
    const body = h.turns()[0].body;
    if (agent) {
      assert.equal(body.message, 'Spoken prompt');
      assert.deepEqual(body.images, [image]);
    } else {
      const parts = body.messages.at(-1).content;
      assert.equal(parts.find((p: any) => p.type === 'text').text, 'Spoken prompt');
      assert.equal(parts.find((p: any) => p.type === 'image_url').image_url.url, image);
    }
    assert.match(h.text(), /Listening - pre-trigger active/);
  });
}
