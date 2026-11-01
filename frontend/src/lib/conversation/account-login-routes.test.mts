import assert from 'node:assert/strict';
import test from 'node:test';
import {routeHarness} from './conversation-route-test-helpers.mts';

for(const page of ['text','vision'] as const)for(const agent of [false,true])test(`${page} ${agent?'Agent':'Chat'} requires a manually entered account independent of observed IP and sends its exact credentials`,async t=>{
  const h=routeHarness(t,page,agent,page,{anonymous:true});await h.settle();
  const id=()=>h.renderer.findOne((node:any)=>node.type==='input'&&node.props.name==='access-id');
  const password=()=>h.renderer.findOne((node:any)=>node.type==='input'&&node.props.name==='access-token');
  const login=()=>h.renderer.findOne((node:any)=>node.type==='button'&&h.renderer.text(node)==='登录');
  assert.equal(id().props.value,'');assert.notEqual(id().props.readOnly,true);assert.equal(id().props.maxLength,256);assert.equal(id().props.autoComplete,'off');
  assert.equal(h.renderer.findOne((node:any)=>node.type==='input'&&node.props.name==='access-ip').props.readOnly,true);
  assert.equal(h.renderer.findOne((node:any)=>node.type==='input'&&node.props.name==='access-ip').props.value,'192.168.1.30');
  assert.equal(login().props.disabled,true);
  const submit=()=>h.renderer.act(()=>h.renderer.findOne((node:any)=>node.type==='form').props.onSubmit({preventDefault(){}}));
  h.renderer.act(()=>password().props.onChange({target:{value:'  exact password\t'}}));assert.equal(login().props.disabled,true);submit();await h.settle();assert.deepEqual(h.authRequests,[]);
  h.renderer.act(()=>id().props.onChange({target:{value:' 研发 Alice #1 👩‍💻 '}}));h.renderer.act(()=>password().props.onChange({target:{value:''}}));
  assert.equal(login().props.disabled,true);submit();await h.settle();assert.deepEqual(h.authRequests,[]);
  h.renderer.act(()=>password().props.onChange({target:{value:'  exact password\t'}}));assert.equal(login().props.disabled,false);
  submit();await h.settle();assert.deepEqual(h.authRequests,[{path:'/auth/login',body:{id:' 研发 Alice #1 👩‍💻 ',password:'  exact password\t'}}]);
  assert.equal(h.network.filter(path=>path==='/config').length,1);assert.equal(h.calls.length,0);
  assert.equal([...h.storage.values()].some(value=>/研发 Alice|exact password/.test(value)),false);
  await h.openAccount();assert.match(h.text(),/研发 Alice #1 👩‍💻/);assert.equal(h.renderer.findOne((node:any)=>node.type==='dd'&&h.renderer.text(node)===' 研发 Alice #1 👩‍💻 ').props.className.includes('whitespace-pre-wrap'),true);assert.match(h.text(),/192\.168\.1\.30/);
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&h.renderer.text(node)==='关闭'));
  await h.submit('Explicit request after account login');assert.equal(h.calls.length,1);
  assert.doesNotMatch(JSON.stringify(h.calls[0].body),/研发 Alice|exact password/);
  await h.requestUnauthorized();
  assert.equal(id().props.value,' 研发 Alice #1 👩‍💻 ');assert.equal(password().props.value,'');
  h.renderer.act(()=>password().props.onChange({target:{value:'fresh-password'}}));submit();await h.settle();
  assert.equal(h.authRequests.length,2);assert.deepEqual(h.authRequests[1].body,{id:' 研发 Alice #1 👩‍💻 ',password:'fresh-password'});
  assert.equal(h.calls.length,1);assert.equal(h.network.filter(path=>path==='/config').length,1);assert.equal(h.deleted.length,0);
});

for(const page of ['text','vision'] as const)for(const agent of [false,true])test(`${page} ${agent?'Agent':'Chat'} wrong credentials retain the account, clear the password, and expose no account existence`,async t=>{
  const h=routeHarness(t,page,agent,page,{anonymous:true,loginFailure:true});await h.settle();
  const account=h.renderer.findOne((node:any)=>node.type==='input'&&node.props.name==='access-id');
  h.renderer.act(()=>account.props.onChange({target:{value:' 研发 Alice #1 👩‍💻 '}}));
  const secret=h.renderer.findOne((node:any)=>node.type==='input'&&node.props.name==='access-token');
  h.renderer.act(()=>secret.props.onChange({target:{value:'wrong-password'}}));
  h.renderer.act(()=>h.renderer.findOne((node:any)=>node.type==='form').props.onSubmit({preventDefault(){}}));await h.settle();
  assert.equal(h.authRequests.length,1);assert.equal(h.renderer.findOne((node:any)=>node.type==='input'&&node.props.name==='access-id').props.value,' 研发 Alice #1 👩‍💻 ');
  assert.equal(h.renderer.findOne((node:any)=>node.type==='input'&&node.props.name==='access-token').props.value,'');
  const message=h.renderer.findOne((node:any)=>node.props.role==='alert');assert.match(h.renderer.text(message),/帐号.*密码/);assert.doesNotMatch(h.renderer.text(message),/不存在|wrong-password|研发 Alice/);
  assert.deepEqual(h.network,['/auth/status','/auth/login']);assert.equal([...h.storage.values()].some(value=>/研发 Alice|wrong-password/.test(value)),false);
});

test('Custom account entry never silently trims or normalizes the submitted account spelling',async t=>{
  const h=routeHarness(t,'vision',false,'vision',{anonymous:true,loginFailure:true});await h.settle();
  const account=()=>h.renderer.findOne((node:any)=>node.type==='input'&&node.props.name==='access-id');
  const exactIds=[' Alice','Alice ','a  b','é','e\u0301','研发 👩‍💻'];
  for(const id of exactIds) {
    h.renderer.act(()=>account().props.onChange({target:{value:id}}));
    h.renderer.act(()=>h.renderer.findOne((node:any)=>node.type==='input'&&node.props.name==='access-token').props.onChange({target:{value:'secret'}}));
    h.renderer.act(()=>h.renderer.findOne((node:any)=>node.type==='form').props.onSubmit({preventDefault(){}}));await h.settle();
    assert.equal((h.authRequests.at(-1)?.body as any).id,id);assert.equal(account().props.value,id);
  }
  assert.equal(h.authRequests.length,exactIds.length);
});


test('account length uses Unicode code points and rejects blank/control names before sending',async t=>{
  const h=routeHarness(t,'text',false,'text',{anonymous:true,loginFailure:true});await h.settle();
  const account=()=>h.renderer.findOne((node:any)=>node.type==='input'&&node.props.name==='access-id');
  const login=()=>h.renderer.findOne((node:any)=>node.type==='button'&&h.renderer.text(node)==='登录');
  h.renderer.act(()=>h.renderer.findOne((node:any)=>node.type==='input'&&node.props.name==='access-token').props.onChange({target:{value:'secret'}}));
  for(const value of [' ', '\u3000', 'a\tb', 'a\u2028b', 'a\ud800b', 'a'.repeat(129), '😀'.repeat(129)]) {
    h.renderer.act(()=>account().props.onChange({target:{value}}));assert.equal(login().props.disabled,true);
    h.renderer.act(()=>h.renderer.findOne((node:any)=>node.type==='form').props.onSubmit({preventDefault(){}}));await h.settle();
    assert.equal(h.authRequests.length,0);
  }
  const value='😀'.repeat(128);h.renderer.act(()=>account().props.onChange({target:{value}}));assert.equal(login().props.disabled,false);
  h.renderer.act(()=>h.renderer.findOne((node:any)=>node.type==='form').props.onSubmit({preventDefault(){}}));await h.settle();
  assert.deepEqual(h.authRequests[0].body,{id:value,password:'secret'});
});
