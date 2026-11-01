import assert from 'node:assert/strict';
import test from 'node:test';

// Removing the admission check, forwarding credentials externally, or retrying a
// rejected mutation must fail these tests. Only browser I/O is substituted.
const security = await import('./access-security.ts').catch(() => null);
const grant = {authenticated:true,client_ip:'192.168.1.30',method:'token',expires_at:2000000000};
test('unknown admission blocks all business network I/O', async () => {
  assert.ok(security, 'shared access-security module is required');
  let calls = 0; const previous = globalThis.fetch;
  globalThis.fetch = async () => {calls++; return new Response('{}');};
  try {await assert.rejects(security.authenticatedFetch('/api/backend/config'), /authentication_required/); assert.equal(calls,0);} finally {globalThis.fetch=previous;}
});
test('status initializes admission, cookies are same-origin, and a 401 blocks subsequent mutations without replay', async () => {
  assert.ok(security, 'shared access-security module is required');
  const previous = globalThis.fetch; const calls:{url:string,init?:RequestInit}[]=[];
  globalThis.fetch = async (input,init) => {calls.push({url:String(input),init});return String(input).endsWith('/auth/status')?Response.json(grant):Response.json({error:'authentication_required'},{status:401});};
  try {
    await security.fetchAccessStatus();
    const response=await security.authenticatedFetch('/api/backend/v1/chat/stop',{method:'POST',body:'{}',credentials:'include'});
    assert.equal(response.status,401);assert.equal(security.getAccessSnapshot().status?.authenticated,false);
    await assert.rejects(security.authenticatedFetch('/api/backend/v1/chat/stop',{method:'POST'}),/authentication_required/);
    assert.equal(calls.length,2);assert.equal(calls[1].init?.credentials,'same-origin');
  } finally {globalThis.fetch=previous;}
});
test('login sends the untrimmed password only in its body; logout changes admission without business calls', async()=>{
  assert.ok(security, 'shared access-security module is required');
  const previous=globalThis.fetch;const calls:{url:string,init?:RequestInit}[]=[];
  globalThis.fetch=async(input,init)=>{calls.push({url:String(input),init});return Response.json(String(input).endsWith('/logout')?{...grant,authenticated:false,method:null,expires_at:null}:grant);};
  try {
    await security.loginAccess('12345678-1234-5678-9abc-1234567890ab','  secret value\t');
    assert.deepEqual(JSON.parse(String(calls[0].init?.body)),{id:'12345678-1234-5678-9abc-1234567890ab',password:'  secret value\t'});
    assert.equal(calls[0].url,'/api/backend/auth/login');assert.equal(calls[0].init?.credentials,'same-origin');
    await security.logoutAccess();assert.equal(security.getAccessSnapshot().status?.authenticated,false);
    assert.deepEqual(calls.map(call=>call.url),['/api/backend/auth/login','/api/backend/auth/logout']);
  } finally {globalThis.fetch=previous;}
});
test('network failures and malformed status fail closed; external and escaped transports never fetch',async()=>{
  assert.ok(security, 'shared access-security module is required');
  const previous=globalThis.fetch;let calls=0;
  globalThis.fetch=async()=>{calls++;return Response.json(grant);};
  try{
    await security.fetchAccessStatus();
    for(const url of ['https://outside.test/api/backend/config','http://localhost:8090/config','/api/backend/../config','/api/backend/%2e%2e/config','//outside.test/api/backend/config']) await assert.rejects(security.authenticatedFetch(url),/same.origin|gateway/i);
    assert.equal(calls,1);
    globalThis.fetch=async()=>{throw new Error('offline');};await assert.rejects(security.fetchAccessStatus());
    await assert.rejects(security.authenticatedFetch('/api/backend/config'),/authentication_required/);
    globalThis.fetch=async()=>Response.json({authenticated:true});await assert.rejects(security.fetchAccessStatus());
    assert.equal(security.getAccessSnapshot().status?.authenticated ?? false,false);
  }finally{globalThis.fetch=previous;}
});
test('LLMClient and compact use the shared admission and gateway boundary',async()=>{
  assert.ok(security);
  const {LLMClient,getApiBaseUrl}=await import('./api.ts');
  const {runCompactSSE}=await import('./compact-client.ts');
  const previous=globalThis.fetch;let calls=0;
  globalThis.fetch=async(input)=>{calls++;return String(input).endsWith('/auth/status')?Response.json(grant):Response.json({error:'authentication_required'},{status:401});};
  try{
    assert.throws(()=>getApiBaseUrl({configuredBaseUrl:'https://outside.test'}),/gateway|same.origin/i);
    assert.equal(getApiBaseUrl(),'/api/backend');
    await security.fetchAccessStatus();
    await assert.rejects(new LLMClient('/api/backend').getConfig());
    assert.equal(security.getAccessSnapshot().status?.authenticated,false);
    await assert.rejects(runCompactSSE({url:'/api/backend/v1/compact/run',request:{},onEvent:()=>{}} as any),/authentication_required/);
    assert.equal(calls,2);
  }finally{globalThis.fetch=previous;}
});
test('same-origin URL and Request inputs keep request method and body while enforcing cookies',async()=>{
  assert.ok(security);const previousFetch=globalThis.fetch;const windowDescriptor=Object.getOwnPropertyDescriptor(globalThis,'window');
  const calls:{input:RequestInfo|URL;init?:RequestInit}[]=[];
  Object.defineProperty(globalThis,'window',{configurable:true,value:{location:{origin:'https://gateway.test:8443'}}});
  globalThis.fetch=async(input,init)=>{calls.push({input,init});return Response.json(grant);};
  try{
    await security.fetchAccessStatus();
    await security.authenticatedFetch(new URL('https://gateway.test:8443/api/backend/config'));
    const request=new Request('https://gateway.test:8443/api/backend/v1/chat/stop',{method:'POST',body:'{"request_id":"req-valid-id"}'});
    await security.authenticatedFetch(request);
    assert.equal(calls[1].input,'/api/backend/config');assert.equal(calls[2].input,request);
    assert.equal((calls[2].input as Request).method,'POST');assert.equal(await (calls[2].input as Request).clone().text(),'{"request_id":"req-valid-id"}');
    assert.equal(calls[2].init?.credentials,'same-origin');
    await assert.rejects(security.authenticatedFetch(new URL('https://other.test/api/backend/config')),/gateway|same.origin/i);assert.equal(calls.length,3);
  }finally{globalThis.fetch=previousFetch;if(windowDescriptor)Object.defineProperty(globalThis,'window',windowDescriptor);else Reflect.deleteProperty(globalThis,'window');}
});

test('legacy token helper preserves the explicit token request without adding password',async()=>{
  assert.ok(security);const previous=globalThis.fetch;let sent:any;
  globalThis.fetch=async(input,init)=>{sent={url:String(input),body:JSON.parse(String(init?.body)),credentials:init?.credentials};return Response.json(grant);};
  try{
    assert.equal(typeof security.loginTokenAccess,'function');
    await security.loginTokenAccess('12345678-1234-5678-9abc-1234567890ab','old-random-token');
    assert.deepEqual(sent,{url:'/api/backend/auth/login',body:{id:'12345678-1234-5678-9abc-1234567890ab',token:'old-random-token'},credentials:'same-origin'});
  }finally{globalThis.fetch=previous;}
});

for (const [status, expected, forbidden] of [
  [400, /帐号.*格式|格式.*帐号/, /不存在|网络/],
  [401, /帐号.*密码/, /稍后|网络/],
  [429, /频繁|冷却|等待/, /检查密码|网络/],
  [503, /繁忙|稍后/, /检查密码|网络/],
  [0, /网络|连接/, /检查密码/],
] as const) test(`login ${status || 'network failure'} preserves its actionable error without retrying or exposing credentials`, async () => {
  assert.ok(security);
  const previous = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async () => {
    calls++;
    if (!status) throw new Error('private upstream diagnostic');
    return Response.json({detail:'private upstream diagnostic'}, {status, headers:{'Retry-After':'12'}});
  };
  try {
    await assert.rejects(security.loginAccess('12345678-1234-5678-9abc-1234567890ab', 'do-not-echo-secret'));
    const message = security.getAccessSnapshot().error ?? '';
    assert.match(message, expected);
    assert.doesNotMatch(message, forbidden);
    assert.doesNotMatch(message, /do-not-echo-secret|private upstream|12345678|192\.168/);
    assert.equal(security.getAccessSnapshot().status?.authenticated ?? false, false);
    assert.equal(calls, 1);
  } finally {globalThis.fetch = previous;}
});

test('account identity is parsed exactly, legacy omission is nullable, and admission loss clears stale identity',async()=>{
  assert.ok(security);const previous=globalThis.fetch;
  try {
    for(const account_id of ['alice','Alice',' 研发 Alice #1 👩‍💻 ','a  b','é','e\u0301','\ufeff','\u200d','192.168.1.66','12345678-1234-5678-9ABC-1234567890AB','😀'.repeat(128)]) {
      globalThis.fetch=async()=>Response.json({...grant,account_id});
      await security.fetchAccessStatus();assert.equal(security.getAccessSnapshot().status?.account_id,account_id);
    }
    globalThis.fetch=async()=>Response.json(grant);await security.fetchAccessStatus();assert.equal(security.getAccessSnapshot().status?.account_id,null);
    globalThis.fetch=async()=>Response.json({...grant,account_id:'12345678-1234-5678-9abc-1234567890ab'});await security.fetchAccessStatus();
    globalThis.fetch=async()=>new Response('{}',{status:401});await security.authenticatedFetch('/api/backend/config');
    assert.equal(security.getAccessSnapshot().status?.account_id,null);
  }finally{globalThis.fetch=previous;}
});

test('malformed or contradictory account identities fail closed without retaining the previous account',async()=>{
  assert.ok(security);const previous=globalThis.fetch;
  try {
    for(const payload of [
      ...['',' ','\u3000','a\x00b','a\x7fb','a\x85b','a\u2028b','a\u2029b','a\ud800b','a'.repeat(129),'😀'.repeat(129),42,{},[]].map(account_id=>({...grant,account_id})),
      {...grant,method:'allowlist',expires_at:null,account_id:'12345678-1234-5678-9abc-1234567890ab'},
      {...grant,authenticated:false,method:null,expires_at:null,account_id:'12345678-1234-5678-9abc-1234567890ab'},
    ]) {
      globalThis.fetch=async()=>Response.json({...grant,account_id:'12345678-1234-5678-9abc-1234567890ab'});await security.fetchAccessStatus();
      globalThis.fetch=async()=>Response.json(payload);await assert.rejects(security.fetchAccessStatus());
      assert.equal(security.getAccessSnapshot().status?.authenticated,false);assert.equal(security.getAccessSnapshot().status?.account_id,null);
    }
  }finally{globalThis.fetch=previous;}
});


test('allowlist reasons come only from authenticated allowlist status and are cleared on denial',async()=>{
  assert.ok(security);const previous=globalThis.fetch;
  try {
    for(const allowlist_reason of ['local','ingress','bypass',null,undefined]) {
      globalThis.fetch=async()=>Response.json({...grant,method:'allowlist',expires_at:null,allowlist_reason});
      const status=await security.fetchAccessStatus();assert.equal(status.allowlist_reason,allowlist_reason ?? null);
      globalThis.fetch=async()=>new Response('{}',{status:401});await security.authenticatedFetch('/api/backend/config');
      assert.equal(security.getAccessSnapshot().status?.allowlist_reason,null);
      assert.equal(security.getAccessSnapshot().status?.account_id,null);
    }
    for(const payload of [
      {...grant,allowlist_reason:'local'},
      {...grant,authenticated:false,method:null,expires_at:null,allowlist_reason:'bypass'},
      ...['unknown',42,{},[]].map(allowlist_reason=>({...grant,method:'allowlist',expires_at:null,allowlist_reason})),
    ]) {
      globalThis.fetch=async()=>Response.json(payload);await assert.rejects(security.fetchAccessStatus());
      assert.equal(security.getAccessSnapshot().status?.allowlist_reason,null);
    }
  }finally{globalThis.fetch=previous;}
});

for(const origin of ['http://localhost:3000','http://127.0.0.1:3000','http://[::1]:3000','https://localhost:8443','http://192.168.1.30:3000','https://gateway.test']) test(`403 diagnostic is scoped to browser local HTTP: ${origin}`,async()=>{
  assert.ok(security);const previous=globalThis.fetch;const descriptor=Object.getOwnPropertyDescriptor(globalThis,'window');
  Object.defineProperty(globalThis,'window',{configurable:true,value:{location:new URL(origin)}});
  globalThis.fetch=async()=>new Response('{}',{status:403});
  try {
    for(const request of [()=>security.fetchAccessStatus(),()=>security.loginAccess('alice','private-secret')]) {
      await assert.rejects(request());const message=security.getAccessSnapshot().error ?? '';
      if(origin.startsWith('http://') && !origin.includes('192.168')) {
        assert.match(message,/local_admin_bypass/);assert.match(message,/如果|若/);assert.match(message,/管理员.*HTTPS.*入口/);
      }else assert.doesNotMatch(message,/local_admin_bypass|HTTPS/);
      assert.doesNotMatch(message,/private-secret|Cookie|192\.168|redirect/i);
    }
  }finally{globalThis.fetch=previous;if(descriptor)Object.defineProperty(globalThis,'window',descriptor);else Reflect.deleteProperty(globalThis,'window');}
});
