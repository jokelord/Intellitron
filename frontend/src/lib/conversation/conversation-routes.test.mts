import {createRequire} from 'node:module';
const require=createRequire(import.meta.url);
import assert from 'node:assert/strict';
import test from 'node:test';
import {routeHarness} from './conversation-route-test-helpers.mts';
const turn=()=>new Promise<void>(resolve=>setImmediate(resolve));
for(const pageMode of ['text','vision'] as const)for(const agentMode of [false,true]){
  test(`${pageMode} ${agentMode?'Agent':'Chat'} preserves user-written time markers on repeat sends and copies only the answer`,async t=>{
    const h = routeHarness(t, pageMode, agentMode);
    await h.settle();
    const raw = 'Clock example\n\n[Turn context]\nCurrent local time: 2026-06-11\n[/Turn context]';
    await h.submit(raw);
    const copies: string[] = [];
    Object.assign(navigator, { clipboard: { writeText: async (text:string) => { copies.push(text); } } });
    h.renderer.click(h.renderer.findOne((node:any) => node.props['aria-label'] === '复制回答'));
    await h.settle();
    assert.deepEqual(copies, ['Visible answer 1']);
    await h.submit(raw);
    for (const {body} of h.calls) {
      assert.equal(agentMode ? body.message : body.messages.at(-1).content, raw);
    }
    assert.notEqual(h.calls[0].body.request_id, h.calls[1].body.request_id);
    assert.equal(h.text().split('Current local time: 2026-06-11').length - 1, 2);
  });
  test(`${pageMode} route ${agentMode?'Agent':'Chat'} submits through actual client and projects one answer`,async(t)=>{
    const h=routeHarness(t,pageMode,agentMode);await h.settle();
    await h.submit('First request');
    assert.equal(h.calls.length,1,h.text());
    const first=h.calls[0];assert.equal(first.path,agentMode?'/v1/agent/chat':'/v1/chat/completions');
    assert.match(first.body.request_id,/^[A-Za-z0-9][A-Za-z0-9._~:-]{7,127}$/);
    if(agentMode)assert.match(first.body.session_id,/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i);
    else assert.match(first.body.session_id,/^chat-/);
    assert.equal(h.accepted[0].request_id,first.body.request_id);assert.equal(h.accepted[0].session_id,first.body.session_id);
    assert.equal(h.text().split('First request').length-1,1,h.text());assert.equal(h.text().split('Visible answer 1').length-1,1,h.text());
    assert.equal(first.body.enable_thinking,false);assert.equal(first.body.enable_local_memory,false);assert.equal('vision_automation'in first.body,false);
    if(agentMode){assert.equal(first.body.message,'First request');assert.deepEqual(first.body.context_messages,[{role:'user',content:'First request'}]);assert.deepEqual(first.body.tool_configuration,{schema_version:1,catalog_revision:'route-tools',manager_agent_tools:['read_file'],basic_agent_tools:['read_file']});}
    else{assert.deepEqual(first.body.messages,[{role:'system',content:'Route system'},{role:'user',content:'First request'}]);assert.equal(first.body.temperature,0);}
    await h.submit('Second request');assert.equal(h.calls.length,2);assert.equal(h.calls[1].body.session_id,first.body.session_id);assert.notEqual(h.calls[1].body.request_id,first.body.request_id);
    if(agentMode)assert.equal('tool_configuration'in h.calls[1].body,false);
    else {
      const second = h.calls[1].body;
      assert.equal(second.enable_local_memory, false);
      assert.equal(second.messages[1].metadata.chat_turn_ref, `chat:${first.body.session_id}:1:user`);
      assert.deepEqual(second.messages.map((m:any) => m.content),
        ['Route system', 'First request', 'Visible answer 1', 'Second request']);
      assert.equal(second.messages.at(-1).metadata, undefined);
    }
    assert.equal(h.text().split('Visible answer 2').length-1,1,h.text());assert.equal(h.mediaCalls(),0);
    const bookmark=JSON.parse(h.storage.get(`llm-session-hub-bookmark:${pageMode}`)!);
    assert.equal(bookmark.pageMode,pageMode);assert.equal(bookmark.interactionMode,agentMode?'agent':'chat');assert.equal(bookmark.sessionId,first.body.session_id);
    assert.equal(h.storage.has(`llm-session-hub-bookmark:${pageMode==='text'?'vision':'text'}`),false);
  });
}

for (const agentMode of [false, true]) test(`Vision ${agentMode ? 'Agent' : 'Chat'} opens and zooms a recovered user image`, async t => {
  const h = routeHarness(t, 'vision', agentMode, 'vision', {recover: true});
  await h.settle();

  const image = 'data:image/jpeg;base64,c2FtcGxl';
  await h.restore({latestAutomationImage: image});

  const {renderer} = h;
  const {HostElement} = require('./route-renderer.cjs');
  HostElement.prototype.showModal = function () {};
  HostElement.prototype.close = function () {};
  t.after(() => {
    delete HostElement.prototype.showModal;
    delete HostElement.prototype.close;
  });
  const thumbnail = renderer.findOne((node: any) => node.type === 'button' && node.props['aria-label'] === '查看图片 1');
  renderer.click(thumbnail);
  const isPreview = (node: any) => node.props.role === 'dialog' && node.props['aria-label'] === '图片预览';
  const dialog = renderer.findOne(isPreview);
  assert.match(renderer.text(dialog), /100%/);
  assert.equal(renderer.findOne((node: any) => node.type === 'img' && node.props.alt === '图片预览').props.src, image);
  const click = (label: string) => renderer.click(renderer.findOne((node: any) => node.props['aria-label'] === label));
  click('放大');
  assert.match(renderer.text(dialog), /125%/);
  click('缩小');
  assert.match(renderer.text(dialog), /100%/);
  click('关闭图片预览');
  assert.equal(renderer.findAll(isPreview).length, 0);
});

for (const boundary of ['Clear', 'mode switch', 'pagehide'] as const) test(`Vision discards pending upload across ${boundary}`, async t => {
  const h = routeHarness(t, 'vision', false);
  await h.settle();
  const originalFetch = globalThis.fetch;
  let finish!: (response: Response) => void;
  t.mock.method(globalThis, 'fetch', (input: RequestInfo | URL, init?: RequestInit) =>
    String(input).endsWith('/process-image-binary')
      ? new Promise<Response>(resolve => { finish = resolve; })
      : originalFetch(input, init));
  const findButton = (label: string) => h.renderer.findOne((node: any) => node.type === 'button' && node.props['aria-label'] === label);
  h.renderer.click(findButton('展开输入操作'));
  const picker = h.renderer.findOne((node: any) => node.type === 'input' && node.props.type === 'file');
  h.renderer.act(() => picker.props.onChange({target: {files: [new File(['synthetic'], 'test.jpg', {type: 'image/jpeg'})]}}));
  await h.settle();
  assert.ok(finish);
  await h.submitKeyboard('Wait for the image');
  assert.match(h.text(), /正在处理图片/);
  assert.equal(h.calls.some(call => call.path === '/v1/chat/completions'), false);
  if (boundary === 'Clear') h.renderer.click(findButton('清空对话'));
  else if (boundary === 'mode switch') await h.changeMode();
  else h.pageHide();
  await h.settle();
  finish(Response.json({image: 'data:image/jpeg;base64,c2FtcGxl'}));
  await h.settle();
  assert.equal(h.renderer.findAll((node: any) => node.type === 'img' && node.props.alt === '待发送图片 1').length, 0);
  if (boundary !== 'pagehide') {
    await h.submit('New message after boundary');
    const sent = h.calls.find(call => ['/v1/agent/chat', '/v1/chat/completions'].includes(call.path));
    assert.ok(sent);
    if (boundary === 'Clear') assert.equal(sent.body.messages.at(-1).content, 'New message after boundary');
    else assert.equal(sent.body.images, undefined);
  }
});

test('Vision blocks button and keyboard Send while an attachment is still processing', async t => {
  const h = routeHarness(t, 'vision', false);
  await h.settle();
  const originalFetch = globalThis.fetch;
  let finish!: (response: Response) => void;
  t.mock.method(globalThis, 'fetch', (input: RequestInfo | URL, init?: RequestInit) =>
    String(input).endsWith('/process-image-binary')
      ? new Promise<Response>(resolve => { finish = resolve; })
      : originalFetch(input, init));
  h.renderer.click(h.renderer.findOne((node: any) => node.type === 'button' && node.props['aria-label'] === '展开输入操作'));
  const picker = h.renderer.findOne((node: any) => node.type === 'input' && node.props.type === 'file');
  h.renderer.act(() => picker.props.onChange({target: {files: [new File(['synthetic'], 'test.jpg', {type: 'image/jpeg'})]}}));
  await h.settle();
  assert.ok(finish);
  await h.submitKeyboard('Wait for attachment');
  const isChatRequest = (call: {path: string}) => call.path === '/v1/chat/completions';
  assert.equal(h.calls.some(isChatRequest), false);
  assert.equal(h.renderer.findOne((node: any) => node.type === 'button' && node.props['aria-label'] === '发送').props.disabled, true);
  assert.match(h.text(), /正在处理图片/);
  const image = 'data:image/jpeg;base64,c2FtcGxl';
  finish(Response.json({image}));
  await h.settle();
  await h.submit('Wait for attachment');
  const sent = h.calls.find(isChatRequest);
  assert.ok(sent);
  const imagePart = sent.body.messages.at(-1).content.find((part: any) => part.type === 'image_url');
  assert.equal(imagePart.image_url.url, image);
});

test('Vision rotates only a captured attachment and sends the result after a duplicate neighbor is removed', async t => {
  const h = routeHarness(t, 'vision', false);
  await h.settle();
  const { HostElement } = require('./route-renderer.cjs');
  const { browserMediaSourceRegistry } = require('../vision-automation/media-source-registry.ts');
  const original = 'data:image/jpeg;base64,b3JpZ2luYWw=';
  const rotated = 'data:image/jpeg;base64,cm90YXRlZA==';
  const originalFetch = globalThis.fetch;
  t.mock.method(globalThis, 'fetch', (request: RequestInfo | URL, init?: RequestInit) => String(request).endsWith('/process-image-binary')
    ? Promise.resolve(Response.json({ image: original }))
    : originalFetch(request, init));
  t.mock.method(navigator.mediaDevices, 'enumerateDevices', async () => [
    { kind: 'videoinput', deviceId: 'route-camera', label: 'Test camera', groupId: '' },
  ]);
  t.mock.method(navigator.mediaDevices, 'getUserMedia', async () => {
    const stream = { active: true, getTracks: () => [track], getVideoTracks: () => [track] };
    const track = { stop() { stream.active = false; } };
    return stream;
  });
  const methods = {
    readyState: 2, videoWidth: 640, videoHeight: 480, play: async () => undefined,
    getContext: () => ({ drawImage() {}, translate() {}, rotate() {} }),
    toBlob: (callback: (result: Blob) => void) => callback(new Blob(['jpeg'], { type: 'image/jpeg' })),
  };
  Object.assign(HostElement.prototype, methods);
  let finishDecode!: () => void;
  const globals = {
    Image: class {
      naturalWidth = 640; naturalHeight = 480;
      decode() { return new Promise<void>((resolve) => { finishDecode = resolve; }); }
    },
    FileReader: class {
      result = rotated;
      onload?: () => void;
      readAsDataURL() { this.onload?.(); }
    },
  };
  const previousGlobals = Object.keys(globals).map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)] as const);
  Object.assign(globalThis, globals);
  t.after(() => {
    browserMediaSourceRegistry.releaseOwner('manual-photo');
    browserMediaSourceRegistry.clearDeviceCache();
    for (const name of Object.keys(methods)) delete HostElement.prototype[name];
    for (const [key, value] of previousGlobals) {
      if (value) Object.defineProperty(globalThis, key, value);
      else Reflect.deleteProperty(globalThis, key);
    }
  });
  const button = (label: string) => h.renderer.findOne((node: any) => node.type === 'button' && node.props['aria-label'] === label);
  h.renderer.click(button('展开输入操作'));
  const fileInput = h.renderer.findOne((node: any) => node.type === 'input' && node.props.type === 'file');
  h.renderer.act(() => fileInput.props.onChange({ target: { files: [new File(['file'], 'still.jpg', { type: 'image/jpeg' })] } }));
  await h.settle();
  h.renderer.click(button('手动拍照'));
  await h.settle();
  h.renderer.click(h.renderer.findOne((node: any) => node.type === 'button' && h.renderer.text(node) === '开启摄像头'));
  await h.settle();
  h.renderer.click(h.renderer.findOne((node: any) => node.type === 'button' && node.props.title === '点击拍照'));
  await h.settle();

  assert.equal(h.renderer.findAll((node: any) => node.props.title === '逆时针旋转 90°').length, 1);
  h.renderer.click(button('逆时针旋转图片 2 90°'));
  assert.equal(button('逆时针旋转图片 2 90°').props.disabled, true);
  h.renderer.click(button('删除待发送图片 1'));
  await h.submitKeyboard('Wait for rotated camera photo');
  assert.equal(h.calls.some(call => call.path === '/v1/chat/completions'), false);

  finishDecode();
  await h.settle();
  assert.equal(h.renderer.findOne((node: any) => node.type === 'img' && node.props.alt === '待发送图片 1').props.src, rotated);
  assert.equal(button('逆时针旋转图片 1 90°').props.disabled, false);
  await h.submit('Send the rotated camera photo');
  const sent = h.calls.find(call => call.path === '/v1/chat/completions');
  assert.equal(sent?.body.messages.at(-1).content.find((part: any) => part.type === 'image_url').image_url.url, rotated);
});

for(const agentMode of [false,true])test(`direct Vision with text backend keeps ordinary ${agentMode?'Agent':'Chat'} input and has no media controls`,async(t)=>{
  const h=routeHarness(t,'vision',agentMode,'text');await h.settle();
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&node.props['aria-label']==='展开输入操作'));
  assert.equal(h.renderer.findAll((node:any)=>node.type==='input'&&node.props.type==='file').length,0);
  assert.equal(h.renderer.findAll((node:any)=>node.type==='button'&&(/上传图片|拍照|摄像头/.test(String(node.props.title??node.props['aria-label']??'')))&&!node.props.disabled).length,0);
  await h.submit('Text on direct Vision');
  assert.equal(h.calls.length,1,h.text());assert.equal(h.mediaCalls(),0);
  assert.equal(h.text().split('Visible answer 1').length-1,1,h.text());
  assert.equal('images'in h.calls[0].body,false);
});

for(const pageMode of ['text','vision'] as const)for(const agentMode of [false,true])test(`${pageMode} ${agentMode?'Agent':'Chat'} Stop targets its accepted active request without stop-all`,async(t)=>{
  const h=routeHarness(t,pageMode,agentMode);await h.settle();h.holdResponses();await h.submit('Long request');
  const body=h.calls[0].body;
  assert.match(h.text(),/Partial answer 1/);
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&node.props.title==='停止'));await h.settle();
  const stop=h.calls.find(call=>call.path===(agentMode?'/v1/agent/stop':'/v1/chat/stop'));
  assert.ok(stop,h.text());
  if(agentMode)assert.equal(stop.body.session_id,body.session_id);else assert.deepEqual(stop.body,{request_id:body.request_id});
  assert.equal(h.calls.some(call=>call.path.includes('stop-all')),false);
  assert.equal(h.calls[0].signal?.aborted,true,'Stop must close its captured browser transport');
  h.finishHeld(0,'Late answer after stop');await h.settle();
  assert.doesNotMatch(h.text(),/Late answer after stop/);
  await h.submit('After stop request');
  const inference=h.calls.filter(call=>call.path==='/v1/agent/chat'||call.path==='/v1/chat/completions');
  assert.equal(inference.length,2,'stable old terminal must not strand the next ordinary admission');
  assert.equal(inference[1].body.session_id,body.session_id);
  if(agentMode)assert.equal('tool_configuration'in inference[1].body,false);
  h.finishHeld(1,' completed after stop');await h.settle();
  assert.match(h.text(),/Partial answer 2 completed after stop/);
  assert.equal(h.renderer.findAll((node:any)=>node.type==='button'&&node.props.title==='停止').length,0);
});

for(const pageMode of ['text','vision'] as const)for(const agentMode of [false,true])test(`${pageMode} ${agentMode?'Agent':'Chat'} Clear rejects old stream deltas and terminal while a replacement is active`,async(t)=>{
  const h=routeHarness(t,pageMode,agentMode);await h.settle();h.holdResponses();await h.submit('Old task');
  const old=h.calls[0].body;
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&node.props['aria-label']==='清空对话'));await h.settle();
  assert.doesNotMatch(h.text(),/Old task|Partial answer 1/);
  await h.submit('Replacement task');
  const next=h.calls.find((call,index)=>index>0&&(call.path==='/v1/agent/chat'||call.path==='/v1/chat/completions'))!.body;
  assert.notEqual(next.session_id,old.session_id);assert.notEqual(next.request_id,old.request_id);
  h.finishHeld(0,'Late old delta');await h.settle();
  assert.doesNotMatch(h.text(),/Late old delta|Old task/);
  assert.equal(h.renderer.findAll((node:any)=>node.type==='button'&&node.props.title==='停止').length,1,'old terminal must not release replacement busy ownership');
  h.finishHeld(1,' Current tail');await h.settle();
  assert.equal(h.text().split('Replacement task').length-1,1,h.text());assert.match(h.text(),/Partial answer 2 Current tail/);
});

for(const pageMode of ['text','vision'] as const)for(const agentMode of [false,true]) {
  test(`${pageMode} recovered ${agentMode?'Agent':'Chat'} Stop targets the current journal request and retires its subscriber`,async t=>{
    const h=routeHarness(t,pageMode,agentMode,pageMode,{recover:true});await h.settle();await h.restore();
    assert.match(h.text(),/Recovered answer 2/);
    h.emitHistoricalTerminal();await h.settle();
    assert.equal(h.renderer.findAll((node:any)=>node.type==='button'&&node.props.title==='停止').length,1,'historical done must not unlock current recovery');
    h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&node.props.title==='停止'));await h.settle();
    const stop=h.calls.find(call=>call.path===(agentMode?'/v1/agent/stop':'/v1/chat/stop'));
    assert.ok(stop,h.text());
    if(agentMode){assert.equal(stop.body.session_id,h.recoveredSessionId);assert.equal(stop.body.expected_request_id,h.recoveredRequestId);}
    else assert.equal(stop.body.request_id,h.recoveredRequestId);
    assert.equal(h.recoverySignal()?.aborted,true);
    h.holdResponses();await h.submit('New after recovery stop');
    if (!agentMode) {
      const resumed = h.calls.find(call => call.path === '/v1/chat/completions')!.body;
      assert.deepEqual(resumed.messages.filter((m:any) => m.role === 'user').map((m:any) => [m.content, m.metadata?.chat_turn_ref]), [
        ['Recovered task 1', `chat:${h.recoveredSessionId}:1:user`],
        ['Recovered task 2', `chat:${h.recoveredSessionId}:2:user`],
        ['New after recovery stop', undefined],
      ]);
    }
    h.finishRecovery('Stale recovered tail');await h.settle();
    assert.doesNotMatch(h.text(),/Stale recovered tail/);
    assert.equal(h.renderer.findAll((node:any)=>node.type==='button'&&node.props.title==='停止').length,1);
    h.finishHeld(0,' replacement done');await h.settle();
  });
  test(`${pageMode} recovered ${agentMode?'Agent':'Chat'} mode switch preserves producer and blocks late replay writes`,async t=>{
    const h=routeHarness(t,pageMode,agentMode,pageMode,{recover:true});await h.settle();await h.restore();
    const bookmark=h.storage.get(`llm-session-hub-bookmark:${pageMode}`);
    await h.changeMode();
    assert.equal(h.recoverySignal()?.aborted,true);
    assert.equal(h.storage.get(`llm-session-hub-bookmark:${pageMode}`),bookmark);
    assert.equal(h.calls.some(call=>call.path.includes('/stop')),false);assert.equal(h.deleted.length,0);
    h.holdResponses();await h.submit('Replacement after mode switch');
    h.finishRecovery('Late recovery overwrite');await h.settle();
    assert.doesNotMatch(h.text(),/Late recovery overwrite/);assert.match(h.text(),/Replacement after mode switch/);
    h.finishHeld(0,' done');await h.settle();
  });
  for(const failure of ['404','transient'] as const)test(`${pageMode} ${agentMode?'Agent':'Chat'} recovery ${failure} exposes settlement and preserves retry ownership`,async t=>{
    const h=routeHarness(t,pageMode,agentMode,pageMode,{recover:true,recoveryFailure:failure});await h.settle();await h.restore();
    assert.match(h.text(),failure==='404'?/Saved session has expired/:/Recovery transport offline/);
    assert.equal(h.renderer.findAll((node:any)=>node.type==='button'&&h.renderer.text(node)==='恢复运行中的任务').length,1);
    if(failure==='404'){
      h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&h.renderer.text(node)==='Dismiss'));await h.settle();
      assert.equal(h.storage.has(`llm-session-hub-bookmark:${pageMode}`),false);assert.equal(h.deleted.length,0);
    }else{
      assert.ok(h.storage.get(`llm-session-hub-bookmark:${pageMode}`));
      h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&h.renderer.text(node)==='Retry'));await h.settle();
      assert.equal(h.recoveryFetches(),2);assert.match(h.text(),/Recovered answer 2/);
    }
  });
}

const scheduledProgram = { steps: [], scheduledMessages: [{id:'schedule-1',time:'23:59:59',recurrence:'once',day_count:1,message:'Scheduled delivery',photo:[]}] };
for (const agentMode of [false, true]) test(`direct Vision text backend retains templates and plain scheduled Cycle in ${agentMode?'Agent':'Chat'}`, async t => {
  const h = routeHarness(t, 'vision', agentMode, 'text', {cycleEnabled:true,cycleProgram:scheduledProgram});
  await h.settle();await h.openCycle();
  assert.equal(h.renderer.findAll((node:any)=>node.type==='input'&&node.props.type==='file').length,0);
  assert.equal(h.renderer.findAll((node:any)=>node.type==='input'&&node.props.placeholder==='e.g. 0, 1').length,0);
  h.renderer.click(h.renderer.findOne((node:any)=>node.props['data-testid']==='message-template-trigger'));
  h.renderer.click(h.renderer.findOne((node:any)=>node.props['data-testid']==='message-template-item-0'));
  assert.equal(h.renderer.findOne((node:any)=>node.type==='textarea'&&String(node.props.className).includes('chat-input-textarea')).props.value,'Route template');
  await h.startCycle();
  const start = h.calls.find(call=>call.path==='/v1/cycle/start');assert.ok(start,h.text());
  assert.deepEqual(start.body.scheduled_messages,scheduledProgram.scheduledMessages);
  assert.equal('pageMode' in start.body,false);assert.equal(h.mediaCalls(),0);
  const bookmark = h.storage.get('cycle-active-run:v2:vision');assert.ok(bookmark);
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&node.props['aria-label']==='清空对话'));await h.settle();
  assert.equal(h.storage.get('cycle-active-run:v2:vision'),bookmark);
  assert.equal(start.signal?.aborted,false,'Clear must retain the running Cycle subscription');
  assert.equal(h.calls.some(call=>call.path==='/v1/cycle/stop'),false);
  h.advanceScheduledCycle();await h.settle();
  assert.match(h.text(),/Scheduled delivery/,'scheduled user message still projects after Clear');
  assert.ok(JSON.parse(h.storage.get('cycle-active-run:v2:vision')!).cursor>JSON.parse(bookmark!).cursor,'running journal still advances after Clear');
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&h.renderer.text(node)==='Stop'));await h.settle();
  assert.ok(h.calls.find(call=>call.path==='/v1/cycle/stop'));assert.equal(h.storage.has('cycle-active-run:v2:vision'),false);
});

test('direct Vision text backend rejects saved photo Cycle without media or stored program changes',async t=>{
  const program={steps:[{type:'message',message:'photo task',photo:[0]}],scheduledMessages:[]};
  const h=routeHarness(t,'vision',false,'text',{cycleEnabled:true,cycleProgram:program});await h.settle();
  const saved=h.storage.get('cycle-editor-state');await h.openCycle();await h.startCycle();
  assert.match(h.text(),/steps\[0\]\.photo/);assert.equal(h.calls.some(call=>call.path==='/v1/cycle/start'),false);
  assert.equal(h.storage.get('cycle-editor-state'),saved);assert.equal(h.storage.has('cycle-active-run:v2:vision'),false);assert.equal(h.mediaCalls(),0);
});

test('Vision Clear cancels pending camera start before it posts a Cycle',async t=>{
  const h=routeHarness(t,'vision',false,'vision',{cycleEnabled:true,cycleProgram:{steps:[{type:'message',message:'photo task',photo:[0]}],scheduledMessages:[]}});
  await h.settle();await h.openCycle();await h.startCycle();
  assert.ok(h.storage.get('cycle-active-run:v2:vision'));
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&node.props['aria-label']==='清空对话'));await h.settle();
  assert.equal(h.storage.has('cycle-active-run:v2:vision'),false);
  assert.equal(h.calls.some(call=>call.path==='/v1/cycle/start'||call.path==='/v1/cycle/stop'),false);assert.equal(h.mediaCalls(),0);
});

for(const agentMode of [false,true])for(const boundary of ['pagehide','unmount'] as const)test(`Vision recovered ${agentMode?'Agent':'Chat'} ${boundary} detaches without stopping or deleting producer`,async t=>{
  const h=routeHarness(t,'vision',agentMode,'vision',{recover:true});await h.settle();await h.restore();
  const bookmark=h.storage.get('llm-session-hub-bookmark:vision');
  if(boundary==='pagehide')h.pageHide();else h.unmount();
  await h.settle();assert.equal(h.recoverySignal()?.aborted,true);
  assert.equal(h.calls.some(call=>call.path.includes('/stop')),false);assert.equal(h.deleted.length,0);
  assert.equal(h.storage.get('llm-session-hub-bookmark:vision'),bookmark);
});

for(const pageMode of ['text','vision'] as const)test(`${pageMode} recovered Chat missing identity keeps attachment busy with a diagnostic`,async t=>{
  const h=routeHarness(t,pageMode,false,pageMode,{recover:true,missingRecoveryRequestId:true});await h.settle();await h.restore();
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&node.props.title==='停止'));await h.settle();
  assert.match(h.text(),/request identity|request ID/);assert.equal(h.recoverySignal()?.aborted,false);
  assert.equal(h.calls.some(call=>call.path==='/v1/chat/stop'),false);
  assert.equal(h.renderer.findAll((node:any)=>node.type==='button'&&node.props.title==='停止').length,1);
});

for (const pageMode of ['text', 'vision'] as const) test(`${pageMode} recovered legacy Agent may Stop by session when journal has no request identity`, async t => {
  const h = routeHarness(t, pageMode, true, pageMode, {recover:true,missingRecoveryRequestId:true});
  await h.settle();await h.restore();
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&node.props.title==='停止'));await h.settle();
  const stop = h.calls.find(call=>call.path==='/v1/agent/stop');assert.ok(stop,h.text());
  assert.deepEqual(stop.body,{session_id:h.recoveredSessionId});
  assert.equal(h.calls.some(call=>call.path.includes('stop-all')),false);assert.equal(h.recoverySignal()?.aborted,true);
  h.holdResponses();await h.submit('After legacy recovery stop');
  h.finishRecovery('Late legacy recovery tail');await h.settle();
  assert.doesNotMatch(h.text(),/Late legacy recovery tail/);assert.match(h.text(),/After legacy recovery stop/);
  h.finishHeld(0,' completed');await h.settle();
});

// SessionProducerPublisher.accept adds request_id only to acceptance; publish
// forwards turn/domain records unchanged (backend/session_hub_runtime.py).
for (const pageMode of ['text', 'vision'] as const) for (const agentMode of [false, true]) {
  test(`${pageMode} ${agentMode?'Agent':'Chat'} recovery production wire projects idless domains and keeps targeted Stop identity`, async t => {
    const h = routeHarness(t,pageMode,agentMode,pageMode,{recover:true});await h.settle();await h.restore();
    assert.match(h.text(),/Recovered task 1/);assert.match(h.text(),/Recovered answer 1/);
    assert.match(h.text(),/Recovered task 2/);assert.match(h.text(),/Recovered answer 2/);
    h.emitRecoveredDomain({type:'timeline_event',event:{kind:'local_memory_retrieved',session_id:h.recoveredSessionId,turn_index:2,chunks:[{text:'Production idless memory'}]}});
    h.emitRecoveredDomain({type:'timeline_event',event:{kind:'compact_started',summary_message_id:'compact-production',metadata:{trigger:'auto',mode:agentMode?'agent':'chat'}}});
    h.emitRecoveredDomain({type:'timeline_event',event:{kind:'compact_delta',summary_message_id:'compact-production',text:'Production idless summary',partial:true}});
    h.emitRecoveredDomain({type:'timeline_event',event:{kind:'compact_completed',summary_message_id:'compact-production',text:'Production idless summary',partial:false,metadata:{}}});
    h.emitRecoveredDomain(agentMode?{type:'content',request_id:'recovered-completed-request',content:'Explicit stale domain'}:{type:'timeline_event',request_id:'recovered-completed-request',event:{kind:'message_delta',source:'chat',display:'chat_bubble',text:'Explicit stale domain',partial:true}});
    await h.settle();
    h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&h.renderer.text(node).startsWith('查看本地记忆')));await h.settle();
    assert.match(h.text(),/Production idless memory/);assert.match(h.text(),/Production idless summary/);
    assert.doesNotMatch(h.text(),/Explicit stale domain/);
    h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&node.props.title==='停止'));await h.settle();
    const stop = h.calls.find(call=>call.path===(agentMode?'/v1/agent/stop':'/v1/chat/stop'));assert.ok(stop);
    assert.equal(agentMode?stop.body.expected_request_id:stop.body.request_id,h.recoveredRequestId);
    h.finishRecovery('Detached idless domain');await h.settle();assert.doesNotMatch(h.text(),/Detached idless domain/);
  });
  test(`${pageMode} ${agentMode?'Agent':'Chat'} recovery production terminal settles after idless result`, async t => {
    const h=routeHarness(t,pageMode,agentMode,pageMode,{recover:true});await h.settle();await h.restore();
    h.finishRecovery(' Idless final tail');await h.settle();
    assert.match(h.text(),/Recovered answer 2 Idless final tail/);
    assert.equal(h.renderer.findAll((node:any)=>node.type==='button'&&node.props.title==='停止').length,0);
    await h.submit('After production recovered terminal');assert.match(h.text(),/Visible answer 1/);
  });
}

for (const pageMode of ['text','vision'] as const) for (const agentMode of [false,true]) test(`${pageMode} ${agentMode?'Agent':'Chat'} Restore cannot steal a pending ordinary admission`, async t => {
  const h=routeHarness(t,pageMode,agentMode,pageMode,{delayAcceptance:true});await h.settle();
  await h.submit('Ordinary admission still pending');
  assert.equal(h.accepted.length,0);assert.equal(h.calls.length,1);
  const request=h.calls[0], bookmark=h.storage.get(`llm-session-hub-bookmark:${pageMode}`);
  const restore=h.renderer.findAll((node:any)=>node.type==='button'&&h.renderer.text(node)==='恢复运行中的任务');
  assert.equal(restore.length,1,'provisional bookmark exposes Restore before acceptance');
  h.renderer.click(restore[0]);await h.settle();
  assert.equal(h.recoveryFetches(),0,'busy ordinary owner must prevent a second Hub attachment');
  assert.match(h.text(),/Ordinary admission still pending/);
  assert.equal(request.signal?.aborted,false);assert.equal(h.storage.get(`llm-session-hub-bookmark:${pageMode}`),bookmark);
  assert.equal(h.calls.some(call=>call.path.includes('/stop')),false);assert.equal(h.deleted.length,0);
  h.releaseAcceptance();await h.settle();
  assert.equal(h.accepted.length,1);assert.equal(h.accepted[0].request_id,request.body.request_id);
  assert.match(h.text(),/Visible answer 1/);assert.match(h.text(),/Ordinary admission still pending/);
  assert.equal(h.renderer.findAll((node:any)=>node.type==='button'&&node.props.title==='停止').length,0);
});

for(const pageMode of ['text','vision'] as const)test(`${pageMode} Agent explicit Stop during a tool call does not offer transport Retry`,async t=>{
  const h=routeHarness(t,pageMode,true,pageMode,{abortAware:true,stopPayloadError:pageMode==='vision'});await h.settle();h.holdResponses();await h.submit('Inspect during tool call');
  h.emitHeld(0,{type:'agent_step',step_type:'tool_call',name:'read_file',input:{path:'pending.txt'},partial:true});await h.settle();
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&node.props.title==='停止'));await h.settle();
  assert.doesNotMatch(h.text(),/Request timeout or aborted|Retry/,h.text());
  await h.submit('After intentional stop');
  assert.equal(h.calls.filter(call=>call.path==='/v1/agent/chat').length,2);
  h.finishHeld(1,' completed next request');await h.settle();
  assert.match(h.text(),/Partial answer 2 completed next request/);
  assert.doesNotMatch(h.text(),/Request timeout or aborted|Retry/);
});

for(const pageMode of ['text','vision'] as const)test(`${pageMode} Agent genuine stream failure still offers recovery Retry`,async t=>{
  const h=routeHarness(t,pageMode,true,pageMode,{abortAware:true});await h.settle();h.holdResponses();await h.submit('Transport failure');
  h.failHeld(0,new Error('Network disconnected'));await h.settle();
  assert.match(h.text(),/Network disconnected/);
  assert.equal(h.renderer.findAll((node:any)=>node.type==='button'&&h.renderer.text(node)==='Retry').length,1);
});
for(const pageMode of ['text','vision'] as const)test(`${pageMode} Agent inactivity abort still offers recovery Retry`,async t=>{
  const h=routeHarness(t,pageMode,true,pageMode,{abortAware:true,agentIdleTimeoutSeconds:.025});await h.settle();h.holdResponses();
  t.mock.timers.enable({apis:['setTimeout']});await h.submit('Idle pending request');
  t.mock.timers.tick(25);await h.settle();
  assert.equal(h.calls[0].signal?.aborted,true);
  assert.match(h.text(),/Request timeout or aborted/);
  assert.equal(h.renderer.findAll((node:any)=>node.type==='button'&&h.renderer.text(node)==='Retry').length,1);
});
test('Vision failed Stop preserves genuine producer error and later transport recovery',async t=>{
  const h=routeHarness(t,'vision',true,'vision',{abortAware:true,stopPayloadError:true,stopRejected:true});await h.settle();h.holdResponses();await h.submit('Stop rejection');
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&node.props.title==='停止'));await h.settle();
  assert.equal(h.calls[0].signal?.aborted,false,'Rejected server Stop must not close browser transport');
  assert.match(h.text(),/Agent execution interrupted/);
  h.failHeld(0,new DOMException('Idle timeout','AbortError'));await h.settle();
  assert.match(h.text(),/Request timeout or aborted/);
  assert.equal(h.renderer.findAll((node:any)=>node.type==='button'&&h.renderer.text(node)==='Retry').length,1);
});

for(const pageMode of ['text','vision'] as const)for(const boundary of ['Clear','mode switch'] as const)test(`${pageMode} Agent ${boundary} ignores abort-aware stale transport errors`,async t=>{
  const h=routeHarness(t,pageMode,true,pageMode,{abortAware:true});await h.settle();h.holdResponses();await h.submit('Retired Agent task');
  if(boundary==='Clear'){
    h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&node.props['aria-label']==='清空对话'));await h.settle();
  }else await h.changeMode();
  assert.equal(h.calls[0].signal?.aborted,true);
  assert.doesNotMatch(h.text(),/Request timeout or aborted|Retry/);
  await h.submit('Current task after retirement');
  h.finishHeld(1,' completed current task');await h.settle();
  assert.match(h.text(),/Partial answer 2 completed current task/);
  assert.doesNotMatch(h.text(),/Request timeout or aborted|Retry/);
});

test('successful Stop cannot reclassify a transport already aborted by inactivity',()=>{
  const {abortStoppedConversation,wasConversationStopped}=require('./conversation-stop.ts');
  const controller=new AbortController();
  const timeoutReason=new DOMException('Inactivity timeout','AbortError');
  controller.abort(timeoutReason);
  abortStoppedConversation(controller);
  assert.equal(controller.signal.reason,timeoutReason);
  assert.equal(wasConversationStopped(controller),false,'an existing timeout must remain eligible for recovery Retry');
});

for(const pageMode of ['text','vision'] as const)for(const agentMode of [false,true])test(`${pageMode} v2 ${agentMode?'Agent':'Chat'} sends MCP only at Agent admission and retains locked settings after Stop`,async t=>{
  const h=routeHarness(t,pageMode,agentMode,pageMode,{toolConfigurationVersion:2,mcpCache:{managerAgentMcpServers:[],basicAgentMcpServers:['rea','removed','offline']}});
  await h.settle();h.holdResponses();await h.submit('MCP request');
  const first=h.calls[0].body;
  if(agentMode)assert.deepEqual(first.tool_configuration,{schema_version:2,catalog_revision:'route-combined',manager_agent_tools:['read_file'],basic_agent_tools:['read_file'],manager_agent_mcp_servers:[],basic_agent_mcp_servers:['rea']});
  else assert.equal('tool_configuration'in first,false);
  await h.openAdvanced();
  const boxes=()=>h.renderer.findAll((n:any)=>n.type==='input'&&n.props['aria-label']?.includes(' MCP '));
  if(agentMode){
    assert.equal(boxes().length,4);assert.equal(boxes().every((n:any)=>n.props.disabled),true);
    assert.equal(boxes().find((n:any)=>n.props['aria-label']==='basic_agent MCP rea').props.checked,true);
    assert.match(h.text(),/已移除或不可用/);
  }else assert.equal(boxes().length,0);
  h.renderer.click(h.renderer.findOne((n:any)=>n.type==='button'&&h.renderer.text(n)==='取消'));await h.settle();
  h.renderer.click(h.renderer.findOne((n:any)=>n.type==='button'&&n.props.title==='停止'));await h.settle();
  await h.submit('After MCP Stop');assert.equal('tool_configuration'in h.calls.at(-1)!.body,false);
  h.finishHeld(1,' done');await h.settle();
});

for(const pageMode of ['text','vision'] as const)test(`${pageMode} v2 pending request renders captured MCP selection and Clear unlocks it`,async t=>{
  const h=routeHarness(t,pageMode,true,pageMode,{toolConfigurationVersion:2,delayAcceptance:true,mcpCache:{basicAgentMcpServers:['rea']}});
  await h.settle();await h.submit('Pending MCP');await h.openAdvanced();
  const checkbox=h.renderer.findOne((n:any)=>n.props['aria-label']==='basic_agent MCP rea');assert.equal(checkbox.props.checked,true);assert.equal(checkbox.props.disabled,true);
  h.renderer.click(h.renderer.findOne((n:any)=>n.type==='button'&&h.renderer.text(n)==='取消'));await h.settle();
  h.releaseAcceptance();await h.settle();assert.deepEqual(h.accepted[0].tool_configuration.mcp_catalog_revisions,{rea:'rea-r1'});
  h.renderer.click(h.renderer.findOne((n:any)=>n.type==='button'&&n.props['aria-label']==='清空对话'));await h.settle();
  await h.openAdvanced();assert.equal(h.renderer.findOne((n:any)=>n.props['aria-label']==='basic_agent MCP rea').props.disabled,false);
});

for(const pageMode of ['text','vision'] as const)test(`${pageMode} recovered v2 snapshot remains authoritative through Retry and removed catalog entries`,async t=>{
  const snapshot={schema_version:2,catalog_revision:'old-combined',manager_agent_tools:[],basic_agent_tools:['read_file'],manager_agent_mcp_servers:['removed'],basic_agent_mcp_servers:[],locked:true,fingerprint:'old-lock',mcp_catalog_revisions:{removed:'old-r'}};
  const h=routeHarness(t,pageMode,true,pageMode,{toolConfigurationVersion:2,recover:true,recoveryFailure:'transient',recoveredToolConfiguration:snapshot,mcpCache:{basicAgentMcpServers:['rea']}});
  await h.settle();await h.restore();h.renderer.click(h.renderer.findOne((n:any)=>n.type==='button'&&h.renderer.text(n)==='Retry'));await h.settle();
  await h.openAdvanced();
  const removed=h.renderer.findOne((n:any)=>n.props['aria-label']==='manager_agent MCP removed');assert.equal(removed.props.checked,true);assert.equal(removed.props.disabled,true);
  assert.equal(h.renderer.findOne((n:any)=>n.props['aria-label']==='basic_agent MCP rea').props.checked,false);
  h.renderer.click(h.renderer.findOne((n:any)=>n.type==='button'&&h.renderer.text(n)==='取消'));await h.settle();
  h.finishRecovery(' done');await h.settle();await h.submit('Continue frozen MCP context');assert.equal('tool_configuration'in h.calls.at(-1)!.body,false);
});

for(const pageMode of ['text','vision'] as const)for(const agentMode of [false,true])test(`${pageMode} v2 ${agentMode?'Agent':'Chat'} Cycle captures only its submitted candidate`,async t=>{
  const h=routeHarness(t,pageMode,agentMode,pageMode,{toolConfigurationVersion:2,mcpCache:{managerAgentMcpServers:['rea'],basicAgentMcpServers:[]},cycleEnabled:true,cycleProgram:scheduledProgram});
  await h.settle();await h.openCycle();await h.startCycle();const body=h.calls.find(c=>c.path==='/v1/cycle/start')!.body;
  if(agentMode){assert.deepEqual(body.tool_configuration.manager_agent_mcp_servers,['rea']);assert.deepEqual(body.tool_configuration.basic_agent_mcp_servers,[]);}
  else assert.equal('tool_configuration'in body,false);
  const bookmark=JSON.parse(h.storage.get(`cycle-active-run:v2:${pageMode}`)!);assert.equal('tool_configuration'in bookmark,false);assert.equal('managerAgentMcpServers'in bookmark,false);
  h.renderer.click(h.renderer.findOne((n:any)=>n.type==='button'&&h.renderer.text(n)==='Stop'));await h.settle();
});

for(const pageMode of ['text','vision'] as const)test(`${pageMode} v2 admission rejection unlocks MCP and does not freeze a context`,async t=>{
  const h=routeHarness(t,pageMode,true,pageMode,{toolConfigurationVersion:2,toolRejection:'invalid_tool_configuration',mcpCache:{managerAgentMcpServers:['rea'],basicAgentMcpServers:[]}});
  await h.settle();await h.submit('Rejected MCP candidate');assert.equal(h.accepted.length,0);assert.match(h.text(),/工具配置无效/);
  await h.openAdvanced();const box=h.renderer.findOne((n:any)=>n.props['aria-label']==='manager_agent MCP rea');assert.equal(box.props.disabled,false);assert.equal(box.props.checked,true);
  h.renderer.click(h.renderer.findOne((n:any)=>n.type==='button'&&h.renderer.text(n)==='重置为服务器默认值'));await h.settle();
  assert.equal(h.renderer.findOne((n:any)=>n.props['aria-label']==='manager_agent MCP rea').props.checked,false);
  h.renderer.click(h.renderer.findOne((n:any)=>n.type==='button'&&h.renderer.text(n)==='确认'));await h.settle();
  await h.submit('New MCP candidate');assert.equal(h.accepted.length,1);assert.deepEqual(h.calls.at(-1)!.body.tool_configuration.manager_agent_mcp_servers,[]);
});

for(const pageMode of ['text','vision'] as const)test(`${pageMode} mismatched v2 config aliases show a refresh notice instead of a downgraded catalog`,async t=>{
  const h=routeHarness(t,pageMode,true,pageMode,{toolConfigurationVersion:2,malformedToolConfig:true,mcpCache:{basicAgentMcpServers:['rea']}});await h.settle();await h.openAdvanced();
  assert.match(h.text(),/工具目录.*无效.*刷新/);
  assert.equal(h.renderer.findOne((n:any)=>n.type==='button'&&n.props['aria-label']==='发送').props.disabled,true);
});

for (const pageMode of ['text', 'vision'] as const) {
  for (const [uiAgentMode, bookmarkMode] of [[true, 'chat'], [false, 'agent']] as const) {
    test(`${pageMode} Stop routes by recovered ${bookmarkMode} mode even when UI setting is ${uiAgentMode ? 'Agent' : 'Chat'}`, async t => {
      const h = routeHarness(t, pageMode, uiAgentMode, pageMode, {
        recover: true,
        recoveryBookmarkMode: bookmarkMode,
      });
      await h.settle();
      await h.restore();
      assert.match(h.text(), /Recovered answer 2/);
      h.renderer.click(h.renderer.findOne((node: any) => node.type === 'button' && node.props.title === '停止'));
      await h.settle();
      const expectedStopPath = bookmarkMode === 'agent' ? '/v1/agent/stop' : '/v1/chat/stop';
      const unexpectedStopPath = bookmarkMode === 'agent' ? '/v1/chat/stop' : '/v1/agent/stop';
      const stopCall = h.calls.find(call => call.path === expectedStopPath);
      assert.ok(stopCall, `expected ${expectedStopPath}, saw ${JSON.stringify(h.calls.map(c => c.path))}`);
      assert.equal(h.calls.some(call => call.path === unexpectedStopPath), false);
      if (bookmarkMode === 'agent') {
        assert.equal(stopCall.body.session_id, h.recoveredSessionId);
        assert.equal(stopCall.body.expected_request_id, h.recoveredRequestId);
      } else {
        assert.equal(stopCall.body.request_id, h.recoveredRequestId);
      }
    });
  }
}

for (const pageMode of ['text', 'vision'] as const) {
  for (const agentMode of [false, true]) {
    test(`${pageMode} recovered ${agentMode ? 'Agent' : 'Chat'} premature clean EOF offers Retry banner and finalizes streaming state`, async t => {
      const h = routeHarness(t, pageMode, agentMode, pageMode, { recover: true });
      await h.settle();
      await h.restore();
      assert.match(h.text(), /Recovered answer 2/);
      assert.equal(h.renderer.findAll((node: any) => node.type === 'button' && node.props.title === '停止').length, 1);

      h.closeRecoveryPrematurely();
      await h.settle();

      assert.equal(h.renderer.findAll((node: any) => node.type === 'button' && node.props.title === '停止').length, 0);
      assert.match(h.text(), /disconnected before completion/i);
      const retryButton = h.renderer.findOne((node: any) => node.type === 'button' && h.renderer.text(node) === 'Retry');
      h.renderer.click(retryButton);
      await h.settle();
      assert.equal(h.recoveryFetches(), 2);
      h.finishRecovery(' resumed tail');
      await h.settle();
      assert.match(h.text(), /Recovered answer 2 resumed tail/);
    });
  }
}

test('Text page recovered Chat surfaces producer error payload on active assistant bubble', async t => {
  const h = routeHarness(t, 'text', false, 'text', { recover: true });
  await h.settle();
  await h.restore();
  h.emitRecoveredDomain({ type: 'error', error: 'Upstream LLM crashed' });
  h.emitRecoveredDomain({ type: 'done', request_id: h.recoveredRequestId, session_id: h.recoveredSessionId });
  await h.settle();
  assert.match(h.text(), /流式中断: Upstream LLM crashed/);
});

test('Text page surfaces Stop API failure visibly in composer notices', async t => {
  const h = routeHarness(t, 'text', true, 'text', { stopRejected: true });
  await h.settle();
  h.holdResponses();
  await h.submit('Stop failure test');
  h.renderer.click(h.renderer.findOne((node: any) => node.type === 'button' && node.props.title === '停止'));
  await h.settle();
  assert.match(h.text(), /停止 Agent 失败/);
});

for (const pageMode of ['text', 'vision'] as const) {
  for (const agentMode of [false, true]) {
    test(`${pageMode} ${agentMode ? 'Agent' : 'Chat'} Restore ending with standalone manual compact settles terminally and commits migration without error`, async t => {
      const h = routeHarness(t, pageMode, agentMode, pageMode, {
        recover: true,
        recoverLegacyBookmark: true,
        recoverEndsWithManualCompact: true,
      });
      await h.settle();
      const legacyKey = agentMode ? `llm-agent-session-bookmark:${pageMode}` : `llm-chat-transcript:${pageMode}`;
      assert.equal(h.storage.has(legacyKey), true);
      assert.equal(h.storage.has(`llm-session-hub-bookmark:${pageMode}`), false);

      await h.restore();

      assert.match(h.text(), /Recovered task 1/);
      assert.match(h.text(), /Recovered answer 1/);
      assert.match(h.text(), /Recovered manual compact summary/);
      assert.doesNotMatch(h.text(), /disconnected before completion|Retry/i);
      assert.equal(h.renderer.findAll((node: any) => node.type === 'button' && node.props.title === '停止').length, 0);
      assert.equal(h.storage.has(legacyKey), false, 'commitMigration must retire legacy bookmark on terminal manual compact');
      assert.equal(h.storage.has(`llm-session-hub-bookmark:${pageMode}`), true, 'commitMigration must persist canonical bookmark');
    });
  }
}

for (const pageMode of ['text', 'vision'] as const) {
  test(`text and vision routes resume a live mailbox (${pageMode})`, async (t) => {
    const h = routeHarness(t, pageMode, true, pageMode, { recover: true });
    await h.settle();
    await h.restore();
    h.emitRecoveredDomain({
      type: 'orchestration_plan',
      orchestration_id: 'o-live-1',
      stages: [{ stage_id: 0, parallel: true, tools: [{ call_id: 'c-live-1', name: 'dispatching_parallel_agent', args: { child_id: 'reader-b' }, status: 'running' }] }],
    });
    h.emitRecoveredDomain({
      type: 'timeline_event',
      event: {
        kind: 'manager_child_agent_update',
        dispatch_id: 'd-live-1',
        call_id: 'c-live-1',
        assignment_id: 'job-live-1',
        orchestration_id: 'o-live-1',
        child_run_id: 'child-live-1',
        child_name: 'reader-b',
        status: 'running',
        assigned_task: 'Inspect protocols live',
      },
    });
    h.emitRecoveredDomain({
      type: 'timeline_event',
      event: {
        kind: 'agent_message',
        source: 'basic_agent',
        message_id: 'm-live-1',
        mailbox_seq: 1,
        assignment_id: 'job-live-1',
        dispatch_id: 'd-live-1',
        call_id: 'c-live-1',
        orchestration_id: 'o-live-1',
        child_run_id: 'child-live-1',
        child_name: 'reader-b',
        direction: 'child_to_manager',
        message_kind: 'question',
        delivery_state: 'delivered',
        text: 'Live resumed question from reader-b',
      },
    });
    await h.settle();
    const liveRendered = h.text();
    assert.match(liveRendered, /reader-b/);
    assert.match(liveRendered, /Messages \(1\)/);
    assert.match(liveRendered, /Live resumed question from reader-b/);
    h.emitRecoveredDomain({ type: 'content', content: 'Final live mailbox answer' });
    h.emitRecoveredDomain({ type: 'done', request_id: h.recoveredRequestId, session_id: h.recoveredSessionId });
    await h.settle();
    assert.match(h.text(), /Final live mailbox answer/);
  });
}

