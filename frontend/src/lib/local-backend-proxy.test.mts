import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {fileURLToPath} from 'node:url';
import test from 'node:test';
import {GET,POST} from '../app/api/backend/[...path]/route.ts';

test('production Next proxy reaches real local-only ASGI auth/config/SSE/media without Nginx or private Web files',async t=>{
  const root=fileURLToPath(new URL('../../',import.meta.url));
  const child=spawn(`${root}/../.sglang/bin/python`,[`${root}/tests/local_access_asgi_fixture.py`,'3000'],{cwd:`${root}/..`,stdio:['ignore','pipe','pipe']});
  let stderr='';child.stderr.on('data',chunk=>{stderr+=String(chunk);});
  let stdout='';
  const port=await new Promise<number>((resolve,reject)=>{
    const timer=setTimeout(()=>{child.kill();reject(new Error(`ASGI fixture startup timeout: ${stderr}`));},10000);
    child.stdout.on('data',chunk=>{stdout+=String(chunk);const match=stdout.match(/\{"port": (\d+)\}/);if(match){clearTimeout(timer);resolve(Number(match[1]));}});
    child.once('error',error=>{clearTimeout(timer);reject(error);});
    child.once('exit',code=>{clearTimeout(timer);reject(new Error(`ASGI fixture exited ${code}: ${stderr}`));});
  });
  const previous=process.env.BACKEND_API_BASE_URL;
  process.env.BACKEND_API_BASE_URL=`http://127.0.0.1:${port}`;
  t.after(async()=>{if(previous===undefined)delete process.env.BACKEND_API_BASE_URL;else process.env.BACKEND_API_BASE_URL=previous;if(child.exitCode===null){child.kill();await once(child,'exit');}});
  const context=(path:string)=>({params:{path:path.split('/')}});
  const get=async(path:string,headers?:HeadersInit)=>GET(new Request(`http://localhost:3000/api/backend/${path}`,{headers}),context(path));
  const post=async(path:string,body:string|Uint8Array,headers:HeadersInit={})=>POST(new Request(`http://localhost:3000/api/backend/${path}`,{method:'POST',headers:{origin:'http://localhost:3000',...headers},body}),context(path));
  const status=await get('auth/status');assert.equal(status.status,200);
  assert.deepEqual(await status.json(),{authenticated:true,client_ip:'127.0.0.1',method:'allowlist',expires_at:null,account_id:null,allowlist_reason:'local'});
  assert.equal(status.headers.get('set-cookie'),null);
  const config=await get('config');assert.equal(config.status,200);assert.deepEqual(await config.json(),{server:{port},marker:'real-asgi-local-config'});
  const chat=await post('v1/chat/completions','{"message":"hello local backend"}',{'content-type':'application/json'});
  assert.equal(chat.status,200);assert.match(chat.headers.get('content-type')??'',/text\/event-stream/);
  assert.equal(await chat.text(),'data: {"echo": "hello local backend"}\n\ndata: [DONE]\n\n');
  for(const path of ['v1/process-image','v1/process-image-binary','v1/compact/run']) {
    const response=await post(path,new Uint8Array(1_048_577),{'content-type':path.endsWith('binary')?'multipart/form-data; boundary=test':'application/json'});
    assert.equal(response.status,200,path);assert.deepEqual(await response.json(),{bytes:1_048_577});
  }
  const deniedOrigin=await post('v1/chat/completions','{}',{origin:'https://evil.example'});assert.equal(deniedOrigin.status,403);await deniedOrigin.text();
  const missingOrigin=await POST(new Request('http://localhost:3000/api/backend/v1/chat/completions',{method:'POST',body:'{}'}),context('v1/chat/completions'));
  assert.equal(missingOrigin.status,403);await missingOrigin.text();
  const deniedHost=await get('config',{host:'192.168.1.88:3000'});assert.equal(deniedHost.status,403);await deniedHost.text();
  const unknown=await get('process-image');assert.equal(unknown.status,404);await unknown.text();
  const oversizedUnknown=await post('process-image',new Uint8Array(1_048_577));assert.equal(oversizedUnknown.status,413);await oversizedUnknown.text();
  const spoofed=await get('auth/status',{'x-llm-gateway-key':'untrusted','x-llm-client-ip':'192.168.1.99','x-forwarded-for':'192.168.1.99'});
  assert.equal(spoofed.status,200);assert.equal((await spoofed.json()).client_ip,'127.0.0.1');
});
