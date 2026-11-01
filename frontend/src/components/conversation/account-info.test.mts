import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {fileURLToPath} from 'node:url';
import test from 'node:test';
const require=createRequire(import.meta.url);
const {createRenderer,installTask6TypeScriptHook}=require('../../lib/vision-automation/react-component-renderer.cjs');
installTask6TypeScriptHook(fileURLToPath(new URL('../../../',import.meta.url)));
const React=require('react');
const {ConversationSettingsDialog}=require('./ConversationSettingsDialog.tsx');
const security=require('../../lib/access-security.ts');
const grant={authenticated:true,client_ip:'192.168.1.30',method:'token',expires_at:2000000000,account_id:'12345678-1234-5678-9abc-1234567890ab'};
const turn=()=>new Promise<void>(resolve=>setImmediate(resolve));

test('account logout disables its action and blocks duplicate pending submissions without invoking settings actions',async t=>{
  const previous=globalThis.fetch;
  globalThis.fetch=async()=>Response.json(grant);await security.fetchAccessStatus();
  let calls=0;let complete!:(response:Response)=>void;
  globalThis.fetch=async(input,init)=>{
    assert.equal(String(input),'/api/backend/auth/logout');assert.equal(init?.method,'POST');calls++;
    return new Promise<Response>(resolve=>{complete=resolve;});
  };
  const settingsActions:string[]=[];
  const props={open:true,pendingSettings:{},settingsTab:'account',setPendingSettings:()=>settingsActions.push('edit'),setSettingsTab:()=>{},pendingSkinId:'default',setPendingSkinId:()=>{},maxContextLength:8192,agentToolCatalog:{tools:[]},sessionRecord:null,resetDisabled:false,onReset:()=>settingsActions.push('reset'),onCancel:()=>settingsActions.push('cancel'),onDismiss:()=>settingsActions.push('close'),onConfirm:()=>settingsActions.push('confirm')};
  const renderer=createRenderer(React.createElement(ConversationSettingsDialog,props));
  t.after(()=>{renderer.unmount();globalThis.fetch=previous;});
  const button=renderer.findOne((node:any)=>node.type==='button'&&renderer.text(node)==='退出登录');
  const click=button.props.onClick;
  renderer.act(()=>{click();click();});
  assert.equal(calls,1);assert.equal(renderer.findOne((node:any)=>node.type==='button'&&renderer.text(node)==='退出登录').props.disabled,true);
  complete(Response.json({...grant,authenticated:false,method:null,expires_at:null,account_id:null}));
  for(let i=0;i<4;i++){await turn();renderer.flush();}
  assert.equal(renderer.findAll((node:any)=>node.type==='button'&&renderer.text(node)==='退出登录').length,0);
  assert.match(renderer.container.children.map(renderer.text).join(''),/未登录|访问受限/);
  assert.deepEqual(settingsActions,[]);assert.equal(calls,1);
});
