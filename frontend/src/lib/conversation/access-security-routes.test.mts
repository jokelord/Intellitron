import assert from 'node:assert/strict';
import test from 'node:test';
import {routeHarness} from './conversation-route-test-helpers.mts';

for (const page of ['text','vision'] as const) for(const agent of [false,true]) test(`${page} ${agent?'Agent':'Chat'} localhost HTTP admission bootstraps without a login, cookie or Nginx and requires an explicit send`,async t=>{
  const h=routeHarness(t,page,agent,page,{localAdmin:true});await h.settle();
  assert.equal(h.network.filter(path=>path==='/auth/status').length,1);
  assert.equal(h.network.filter(path=>path==='/config').length,1);
  assert.equal(h.renderer.findAll((node:any)=>node.props.role==='dialog'&&node.props['aria-label']==='访问验证').length,0);
  assert.deepEqual(h.authRequests,[]);assert.equal(h.calls.length,0);assert.equal(h.mediaCalls(),0);
  await h.submit('Explicit local task');assert.equal(h.calls.length,1);assert.equal(h.accepted.length,1);
  assert.match(h.text(),/Visible answer 1/);assert.equal(h.deleted.length,0);
});

for(const page of ['text','vision'] as const)for(const agent of [false,true]){
  test(`${page} ${agent?'Agent':'Chat'} anonymous gate suppresses bootstrap, recovery and media until login`,async t=>{
    const h=routeHarness(t,page,agent,page,{anonymous:true,recover:true});await h.settle();
    assert.deepEqual(h.network,['/auth/status']);assert.equal(h.mediaCalls(),0);
    assert.equal(h.recoveryFetches(),0);assert.equal(h.calls.length,0);
    const id=h.renderer.findOne((n:any)=>n.type==='input'&&n.props.name==='access-id');
    assert.match(h.text(),/帐号.*密码/s);
    assert.notEqual(id.props.readOnly,true);assert.equal(id.props.value,'');assert.equal(h.renderer.findOne((n:any)=>n.type==='input'&&n.props.name==='access-ip').props.value,'192.168.1.30');
    h.fillAccount(); const token=h.renderer.findOne((n:any)=>n.type==='input'&&n.props.name==='access-token');assert.equal(token.props.type,'password');
    h.renderer.act(()=>token.props.onChange({target:{value:'test-token'}}));
    const form=h.renderer.findOne((n:any)=>n.type==='form');h.renderer.act(()=>form.props.onSubmit({preventDefault(){}}));await h.settle();
    assert.equal(h.network.filter(p=>p==='/config').length,1);assert.equal(h.mediaCalls(),0);
    assert.deepEqual(h.authRequests,[{path:'/auth/login',body:{id:'12345678-1234-5678-9abc-1234567890ab',password:'test-token'}}]);
    assert.equal([...h.storage.values()].some(v=>v.includes('test-token')),false);
  });
  test(`${page} ${agent?'Agent':'Chat'} auth loss preserves mounted live task and bookmark without Stop, Clear or replay`,async t=>{
    const h=routeHarness(t,page,agent);await h.settle();h.holdResponses();await h.submit('Keep this task');
    const bookmark=h.storage.get(`llm-session-hub-bookmark:${page}`);assert.ok(bookmark);
    await h.revoke();assert.match(h.text(),/Keep this task/);
    assert.equal(h.storage.get(`llm-session-hub-bookmark:${page}`),bookmark);
    assert.equal(h.deleted.length,0);assert.equal(h.calls.length,1);assert.equal(h.recoveryFetches(),0);
    const locked=h.renderer.findOne((n:any)=>n.props['data-access-content']!==undefined);assert.equal(locked.getAttribute('inert'),'');
    assert.equal(h.renderer.findAll((n:any)=>n.type==='input'&&n.props.name==='access-token').length,1);
    h.finishHeld(0,'Retained completed answer');await h.settle();assert.match(h.text(),/Retained completed answer/);
    assert.equal(h.calls.length,1);assert.equal(h.deleted.length,0);
  });
}
test('allowlist gate bootstraps once and explains access without a misleading logout',async t=>{
  const h=routeHarness(t,'vision',false,'vision',{allowlist:true});await h.settle();
  assert.equal(h.network.filter(p=>p==='/config').length,1);assert.doesNotMatch(h.text(),/IP.*白名单|白名单.*IP/);
  await h.openAccount();assert.match(h.text(),/免登录访问/);assert.doesNotMatch(h.text(),/IP.*白名单|白名单.*IP/);
  assert.equal(h.renderer.findAll((n:any)=>n.type==='button'&&h.renderer.text(n)==='退出登录').length,0);
});
for(const page of ['text','vision'] as const)for(const agent of [false,true])test(`${page} ${agent?'Agent':'Chat'} business 401 retains task and never retries the rejected mutation`,async t=>{
  const h=routeHarness(t,page,agent);await h.settle();h.holdResponses();await h.submit('Task before 401');
  const before=h.storage.get(`llm-session-hub-bookmark:${page}`);await h.requestUnauthorized();
  assert.equal(h.renderer.findAll((n:any)=>n.type==='input'&&n.props.name==='access-token').length,1);
  assert.match(h.text(),/Task before 401/);assert.equal(h.deleted.length,0);assert.equal(h.calls.length,1);
  assert.equal(h.storage.get(`llm-session-hub-bookmark:${page}`),before);
  h.fillAccount(); const token=h.renderer.findOne((n:any)=>n.type==='input'&&n.props.name==='access-token');h.renderer.act(()=>token.props.onChange({target:{value:'renewed'}}));
  h.renderer.act(()=>h.renderer.findOne((n:any)=>n.type==='form').props.onSubmit({preventDefault(){}}));await h.settle();
  assert.equal(h.calls.length,1);assert.equal(h.network.filter(p=>p==='/config').length,1);assert.equal(h.recoveryFetches(),0);
  h.finishHeld(0,'Finished retained task');await h.settle();assert.match(h.text(),/Finished retained task/);
});
test('logout and periodic status recheck lock the mounted app without losing its bookmark',async t=>{
  const h=routeHarness(t,'vision',false);await h.settle();h.holdResponses();await h.submit('Preserve across logout');
  const bookmark=h.storage.get('llm-session-hub-bookmark:vision');
  await h.openAccount();
  h.renderer.click(h.renderer.findOne((n:any)=>n.type==='button'&&h.renderer.text(n)==='退出登录'));await h.settle();
  assert.equal(h.network.filter(p=>p==='/auth/logout').length,1);assert.equal(h.storage.get('llm-session-hub-bookmark:vision'),bookmark);
  assert.equal(h.calls.length,1);assert.equal(h.deleted.length,0);h.finishHeld(0,'Completed');await h.settle();
});
test('expiry recheck locks an idle mounted app without waiting for a user action',async t=>{
  const h=routeHarness(t,'text',true);await h.settle();await h.submit('Preserve idle context');
  const bookmark=h.storage.get('llm-session-hub-bookmark:text');await h.expireByPoll();
  assert.equal(h.renderer.findAll((n:any)=>n.type==='input'&&n.props.name==='access-token').length,1);
  assert.equal(h.network.filter(p=>p==='/auth/status').length,2);assert.equal(h.calls.length,1);assert.equal(h.deleted.length,0);
  assert.equal(h.storage.get('llm-session-hub-bookmark:text'),bookmark);assert.match(h.text(),/Preserve idle context/);
});
for(const failure of ['login','status','logout'] as const)test(`${failure} failure shows a recoverable Chinese access error and stays closed`,async t=>{
  const h=routeHarness(t,'text',false,'text',{anonymous:failure!=='logout',loginFailure:failure==='login',statusFailure:failure==='status',logoutFailure:failure==='logout'});await h.settle();
  if(failure==='login'){
    h.fillAccount(); const token=h.renderer.findOne((n:any)=>n.type==='input'&&n.props.name==='access-token');h.renderer.act(()=>token.props.onChange({target:{value:'bad-token'}}));
    h.renderer.act(()=>h.renderer.findOne((n:any)=>n.type==='form').props.onSubmit({preventDefault(){}}));await h.settle();
  }
  if(failure==='logout'){await h.openAccount();h.renderer.click(h.renderer.findOne((n:any)=>n.type==='button'&&h.renderer.text(n)==='退出登录'));await h.settle();}
  assert.match(h.text(),/失败|无法验证/);assert.equal(h.renderer.findAll((n:any)=>n.props.role==='dialog'&&n.props['aria-label']==='访问验证').length,1);
  assert.equal(h.calls.length,0);assert.equal(h.deleted.length,0);
  assert.equal(h.renderer.findOne((n:any)=>n.type==='input'&&n.props.name==='access-token').props.value,'');
});
test('Cycle auth disconnect retains submitted bookmark and reauthentication never resumes or resubmits',async t=>{
  const h=routeHarness(t,'text',false,'text',{cycleEnabled:true,cycleProgram:{steps:[{type:'message',message:'Cycle task'}],scheduledMessages:[]}});await h.settle();
  await h.openCycle();await h.startCycle();assert.equal(h.calls.filter(c=>c.path==='/v1/cycle/start').length,1);
  const before=[...h.storage.entries()].filter(([key])=>key.startsWith('cycle-active-run:v2:'));
  assert.equal(before.length,1);await h.revoke();h.closeCycleStream();await h.settle();
  // A blocked reconnect must settle; regrant must never wake a retry loop.
  await new Promise(resolve=>setTimeout(resolve,1100));await h.settle();
  h.fillAccount(); const token=h.renderer.findOne((n:any)=>n.type==='input'&&n.props.name==='access-token');h.renderer.act(()=>token.props.onChange({target:{value:'renewed'}}));
  h.renderer.act(()=>h.renderer.findOne((n:any)=>n.type==='form').props.onSubmit({preventDefault(){}}));await h.settle();
  await new Promise(resolve=>setTimeout(resolve,2100));await h.settle();
  assert.deepEqual([...h.storage.entries()].filter(([key])=>key.startsWith('cycle-active-run:v2:')),before);
  assert.equal(h.calls.filter(c=>c.path==='/v1/cycle/start').length,1);assert.equal(h.network.some(p=>/\/v1\/cycle\/[^/]+\/events/.test(p)),false);assert.equal(h.deleted.length,0);
});
test('initial Cycle 401 is not accepted, retains no fictitious run, and never retries after login',async t=>{
  const h=routeHarness(t,'text',false,'text',{cycleEnabled:true,cycleStartUnauthorized:true,cycleProgram:{steps:[{type:'message',message:'Denied cycle'}],scheduledMessages:[]}});await h.settle();await h.openCycle();await h.startCycle();
  assert.equal(h.network.filter(p=>p==='/v1/cycle/start').length,1);assert.equal(h.accepted.length,0);
  assert.equal([...h.storage.keys()].some(key=>key.startsWith('cycle-active-run:v2:')),false);
  h.fillAccount(); const token=h.renderer.findOne((n:any)=>n.type==='input'&&n.props.name==='access-token');h.renderer.act(()=>token.props.onChange({target:{value:'renewed'}}));h.renderer.act(()=>h.renderer.findOne((n:any)=>n.type==='form').props.onSubmit({preventDefault(){}}));await h.settle();
  assert.equal(h.network.filter(p=>p==='/v1/cycle/start').length,1);assert.equal(h.deleted.length,0);
});

for(const page of ['text','vision'] as const)for(const agent of [false,true])for(const prior of [false,true])test(`${page} ${agent?'Agent':'Chat'} preaccept 401 ${prior?'preserves its real prior bookmark':'creates no producer or recovery bookmark'} and never resends`,async t=>{
  const h=routeHarness(t,page,agent);await h.settle();
  if(prior)await h.submit('Real previously accepted task');
  const key=`llm-session-hub-bookmark:${page}`;const bookmark=h.storage.get(key);
  const accepted=h.accepted.length;const statuses=h.statuses.length;
  h.rejectNextSend();await h.submit('Rejected before admission');
  assert.equal(h.calls.length,prior?2:1);assert.equal(h.accepted.length,accepted);
  assert.equal(h.storage.get(key),bookmark);assert.equal(h.deleted.length,0);assert.equal(h.recoveryFetches(),0);
  assert.equal(h.statuses.length,statuses);assert.equal(h.renderer.findAll((n:any)=>n.type==='input'&&n.props.name==='access-token').length,1);
  h.fillAccount(); const token=h.renderer.findOne((n:any)=>n.type==='input'&&n.props.name==='access-token');h.renderer.act(()=>token.props.onChange({target:{value:'synthetic-relogin-secret'}}));
  h.renderer.act(()=>h.renderer.findOne((n:any)=>n.type==='form').props.onSubmit({preventDefault(){}}));await h.settle();
  assert.equal(h.calls.length,prior?2:1);assert.equal(h.accepted.length,accepted);assert.equal(h.storage.get(key),bookmark);
  assert.equal(h.deleted.length,0);assert.equal(h.recoveryFetches(),0);
  await h.submit('Explicit new user request');assert.equal(h.calls.length,prior?3:2);assert.equal(h.accepted.length,accepted+1);
  if(prior)assert.equal(h.accepted.at(-1).session_id,h.accepted[0].session_id);
});

for(const page of ['text','vision'] as const)for(const agent of [false,true])test(`${page} ${agent?'Agent':'Chat'} accepted producer identifiers survive auth 401 and subscriber closure without automatic recovery`,async t=>{
  const h=routeHarness(t,page,agent);await h.settle();h.holdResponses();await h.submit('Real accepted producer');
  const accepted={...h.accepted[0]};const key=`llm-session-hub-bookmark:${page}`;const bookmark=h.storage.get(key);assert.ok(bookmark);
  assert.equal(JSON.parse(bookmark).sessionId,accepted.session_id);assert.equal(h.calls[0].body.request_id,accepted.request_id);
  await h.requestUnauthorized();h.failHeld(0,new Error('Access policy closed this subscriber'));await h.settle();
  assert.equal(h.storage.get(key),bookmark);assert.equal(h.calls.length,1);assert.equal(h.deleted.length,0);assert.equal(h.recoveryFetches(),0);
  assert.match(h.text(),/Real accepted producer/);assert.equal(h.accepted[0].request_id,accepted.request_id);assert.equal(h.accepted[0].session_id,accepted.session_id);
  h.fillAccount(); const token=h.renderer.findOne((n:any)=>n.type==='input'&&n.props.name==='access-token');h.renderer.act(()=>token.props.onChange({target:{value:'synthetic-relogin-secret'}}));
  h.renderer.act(()=>h.renderer.findOne((n:any)=>n.type==='form').props.onSubmit({preventDefault(){}}));await h.settle();
  assert.equal(h.storage.get(key),bookmark);assert.equal(h.calls.length,1);assert.equal(h.deleted.length,0);assert.equal(h.recoveryFetches(),0);
});

for(const page of ['text','vision'] as const)for(const agent of [false,true])for(const [reason,label] of [['local','本机免登录'],['ingress','本机免登录（网关）'],['bypass','IP 白名单访问']] as const)test(`${page} ${agent?'Agent':'Chat'} account explains backend ${reason} admission without guessing from source IP`,async t=>{
  const h=routeHarness(t,page,agent,page,{allowlist:true,allowlistReason:reason});await h.settle();await h.openAccount();
  assert.ok(h.text().includes(label));assert.equal(h.renderer.findAll((n:any)=>n.type==='button'&&h.renderer.text(n)==='退出登录').length,0);
  await h.revoke();assert.doesNotMatch(h.text(),/本机免登录|IP 白名单访问/);assert.equal(h.calls.length,0);
});
for(const page of ['text','vision'] as const)for(const agent of [false,true])test(`${page} ${agent?'Agent':'Chat'} local HTTP 403 explains the administrator HTTPS entry while bootstrap remains blocked`,async t=>{
  const h=routeHarness(t,page,agent,page,{statusDenied:true});await h.settle();
  assert.match(h.text(),/local_admin_bypass/);assert.match(h.text(),/管理员.*HTTPS.*入口/);assert.deepEqual(h.network,['/auth/status']);assert.equal(h.mediaCalls(),0);
});
