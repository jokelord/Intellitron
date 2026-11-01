import assert from 'node:assert/strict';
import test from 'node:test';
import {routeHarness} from './conversation-route-test-helpers.mts';

for(const page of ['text','vision'] as const)for(const agent of [false,true])test(`${page} ${agent?'Agent':'Chat'} account info lives only in Settings and switching tabs never saves pending settings`,async t=>{
  const h=routeHarness(t,page,agent);await h.settle();
  assert.doesNotMatch(h.text(),/IP 白名单访问|已登录|退出登录|帐号信息/);
  const stored=h.storage.get('llm-chat-settings');const network=[...h.network];
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&node.props['aria-label']==='设置'));
  const temperature=h.renderer.findOne((node:any)=>node.type==='input'&&node.props.type==='range');
  h.renderer.act(()=>temperature.props.onChange({target:{value:'1.3'}}));
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&h.renderer.text(node)==='帐号信息'));await h.settle();
  const tabs=h.renderer.findAll((node:any)=>node.props.role==='tab');
  assert.deepEqual(tabs.map((node:any)=>h.renderer.text(node)),['常规设置','高级设置','帐号信息']);
  assert.equal(tabs[2].props['aria-selected'],true);
  const panel=h.renderer.findOne((node:any)=>node.props.role==='tabpanel');
  const panelText=h.renderer.text(panel);assert.match(panelText,/192\.168\.1\.30/);assert.match(panelText,/已登录/);assert.match(panelText,/12345678-1234-5678-9abc-1234567890ab/);assert.match(panelText,/有效期|到期/);
  assert.doesNotMatch(panelText,/password|token|cookie|credentials|data\/security|白名单列表/i);
  for(const label of ['确认','重置为服务器默认值'])assert.equal(h.renderer.findAll((node:any)=>node.type==='button'&&h.renderer.text(node)===label).length,0);
  assert.equal(h.storage.get('llm-chat-settings'),stored);assert.deepEqual(h.network,network);
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&h.renderer.text(node)==='常规设置'));
  assert.equal(h.renderer.findOne((node:any)=>node.type==='input'&&node.props.type==='range').props.value,1.3);
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&h.renderer.text(node)==='帐号信息'));
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&h.renderer.text(node)==='关闭'));await h.settle();
  assert.equal(h.storage.get('llm-chat-settings'),stored);assert.deepEqual(h.network,network);assert.equal(h.calls.length,0);assert.equal(h.deleted.length,0);
  assert.doesNotMatch(h.text(),/IP 白名单访问|已登录|退出登录/);
});

for(const page of ['text','vision'] as const)for(const agent of [false,true])test(`${page} ${agent?'Agent':'Chat'} Settings logout retains producer, history and bookmark without Stop/Clear/replay`,async t=>{
  const h=routeHarness(t,page,agent);await h.settle();h.holdResponses();await h.submit('Keep running while I log out');
  const key=`llm-session-hub-bookmark:${page}`;const bookmark=h.storage.get(key);assert.ok(bookmark);
  await h.openAccount();
  h.renderer.click(h.renderer.findOne((node:any)=>node.type==='button'&&h.renderer.text(node)==='退出登录'));await h.settle();
  assert.equal(h.network.filter(path=>path==='/auth/logout').length,1);assert.equal(h.storage.get(key),bookmark);assert.equal(h.deleted.length,0);assert.equal(h.calls.length,1);
  assert.equal(h.network.some(path=>/\/stop$|\/abort/.test(path)),false);
  assert.equal(h.renderer.findAll((node:any)=>node.props.role==='dialog'&&node.props['aria-label']==='访问验证').length,1);
  assert.match(h.text(),/Keep running while I log out/);
  h.finishHeld(0,'Retained producer finished');await h.settle();assert.match(h.text(),/Retained producer finished/);
  h.fillAccount(); const secret=h.renderer.findOne((node:any)=>node.type==='input'&&node.props.name==='access-token');
  h.renderer.act(()=>secret.props.onChange({target:{value:'synthetic-relogin-secret'}}));
  h.renderer.act(()=>h.renderer.findOne((node:any)=>node.type==='form').props.onSubmit({preventDefault(){}}));await h.settle();
  assert.equal(h.calls.length,1);assert.equal(h.storage.get(key),bookmark);assert.equal(h.deleted.length,0);
});

for(const localAdmin of [false,true])test(`${localAdmin?'local':'LAN allowlist'} account shows its observed IP without a misleading logout or extra network request`,async t=>{
  const h=routeHarness(t,'vision',false,'vision',{localAdmin,allowlist:!localAdmin,allowlistReason:localAdmin?'local':'bypass'});await h.settle();const before=[...h.network];
  await h.openAccount();assert.match(h.text(),localAdmin?/本机免登录/:/IP 白名单访问/);assert.match(h.text(),localAdmin?/127\.0\.0\.1/:/192\.168\.1\.30/);
  assert.equal(h.renderer.findAll((node:any)=>node.type==='button'&&h.renderer.text(node)==='退出登录').length,0);
  assert.deepEqual(h.network,before);assert.doesNotMatch(h.renderer.text(h.renderer.findOne((node:any)=>node.props.role==='tabpanel')),/12345678/);assert.equal(h.renderer.findAll((node:any)=>node.type==='dt'&&h.renderer.text(node)==='帐号').length,0);
});
