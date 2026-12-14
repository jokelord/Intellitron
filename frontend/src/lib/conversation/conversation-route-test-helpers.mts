import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {fileURLToPath} from 'node:url';
import test, {type TestContext} from 'node:test';
const require = createRequire(import.meta.url);
const {installTask6TypeScriptHook} = require('../vision-automation/react-component-renderer.cjs');
installTask6TypeScriptHook(fileURLToPath(new URL('../../../', import.meta.url)));
const React = require('react');
const {HostElement,createRouteRenderer} = require('./route-renderer.cjs');
const Module = require('node:module');
const turn = () => new Promise<void>(resolve => setImmediate(resolve));
let currentRouter: any;
const oldLoad = Module._load;
let TextRoute: any, VisionRoute: any, AccessGate: any;
try {
  Module._load = function(request: string, ...args: unknown[]) {
    if(request === 'next/navigation') return {useRouter: () => currentRouter};
    return oldLoad.call(this,request,...args);
  };
  AccessGate = require('../../components/AccessGate.tsx').default;
  TextRoute = require('../../app/page.tsx').default;
  VisionRoute = require('../../app/vision/page.tsx').default;
} finally {Module._load = oldLoad;}

type Mode = 'text'|'vision';
export function routeHarness(t: TestContext, pageMode: Mode, agentMode: boolean, modelType: Mode = pageMode, options: {voiceEnabled?: boolean; toolConfigurationVersion?: 2; malformedToolConfig?: boolean; mcpCache?: {managerAgentMcpServers?: unknown; basicAgentMcpServers?: unknown}; recoveredToolConfiguration?: unknown; toolRejection?: string; recover?: boolean; recoveryBookmarkMode?: 'chat'|'agent'; recoverLegacyBookmark?: boolean; recoverEndsWithManualCompact?: boolean; recoveryFailure?: '404'|'transient'; cycleEnabled?: boolean; cycleProgram?: {steps:any[];scheduledMessages:any[]}; missingRecoveryRequestId?: boolean; delayAcceptance?: boolean; abortAware?: boolean; stopPayloadError?: boolean; stopRejected?: boolean; agentIdleTimeoutSeconds?: number; anonymous?: boolean; allowlist?: boolean; allowlistReason?: 'local'|'ingress'|'bypass'|null; localAdmin?: boolean; statusDenied?: boolean; loginFailure?: boolean; statusFailure?: boolean; logoutFailure?: boolean; cycleStartUnauthorized?: boolean} = {}) {
  const storage = new Map<string,string>();
  const localStorage = {getItem: (key: string) => storage.get(key) ?? null, setItem: (key: string,value: string) => storage.set(key,value), removeItem: (key: string) => storage.delete(key)};
  // Literal cache keys exercise the existing presence-precedence contract.
  storage.set('llm-chat-settings',JSON.stringify({agentMode,enterToSend:true,enableThinking:false,enableLocalMemory:false,systemPrompt:'Route system',managerAgentTools:['read_file'],basicAgentTools:['read_file'],...options.mcpCache,temperature:0,topP:.9,topK:20,repetitionPenalty:1,maxTokens:512}));
  if (options.cycleProgram) storage.set('cycle-editor-state', JSON.stringify({...options.cycleProgram,shareContext:true,showAgentSteps:false}));
  const recoveredIsAgent = (options.recoveryBookmarkMode ?? (agentMode ? 'agent' : 'chat')) === 'agent';
  const recoveredSessionId = recoveredIsAgent ? '11111111-1111-4111-8111-111111111111' : 'chat-recovered';
  const recoveredRequestId = 'recovered-current-request';
  if (options.recover) {
    if (options.recoverLegacyBookmark) {
      if (recoveredIsAgent) {
        storage.set(`llm-agent-session-bookmark:${pageMode}`, JSON.stringify({schemaVersion:1,sessionId:recoveredSessionId,pageMode,createdAt:1}));
      } else {
        storage.set(`llm-chat-transcript:${pageMode}`, JSON.stringify({schemaVersion:1,savedAt:1,messages:[{id:'legacy-a',role:'assistant',content:'',chatResume:{sessionId:recoveredSessionId}}]}));
      }
    } else {
      storage.set(`llm-session-hub-bookmark:${pageMode}`, JSON.stringify({schemaVersion:1,sessionId:recoveredSessionId,pageMode,interactionMode:recoveredIsAgent?'agent':'chat',createdAt:1}));
    }
  }
  let authorized = !options.anonymous;
  let accountId = '12345678-1234-5678-9abc-1234567890ab';
  const network: string[] = [];
  const authRequests: {path:string;body:unknown}[] = [];
  let rejectNextSend = false;
  const calls: {path:string,body:any,signal?:AbortSignal|null}[] = [];
  const accepted: any[] = [], statuses: string[] = [], navigation: string[] = [];
  let mediaCalls = 0;
  const config = {
    ...(options.localAdmin || options.voiceEnabled ? {server:{port:9127}} : {}),
    ...(options.voiceEnabled ? {asr: {
      enabled: true, sample_rate_hz: 16000, capture_frame_ms: 20, max_buffered_frames: 250,
      input_gain_db: 0, input_gain_min_db: -12, input_gain_max_db: 30, input_gain_step_db: 1,
      clip_limit: .999, auto_send: true, streaming: false, websocket_path: '/v1/asr/stream',
      require_secure_context: true, abort_timeout_seconds: .05,
      dictation_magic_send: {commands: [], poll_interval_ms: 100},
      browser_constraints: {echo_cancellation: false, noise_suppression: false, auto_gain_control: false},
    }} : {}),
    model:{model_name:'Route Qwen',model_type:modelType,max_context_length:32768},
    inference:{temperature:.6,top_p:.95,top_k:50,repetition_penalty:1,max_tokens:1024},
    agent:{enabled:agentMode,entry_agent_name:'coordinator_1',tool_configuration_schema_version:1,tool_catalog_revision:'route-tools',business_tool_catalog:[{name:'read_file',order:0}],default_profile_tools:{manager_agent:['read_file'],basic_agent:['read_file']}},
    cycle:{enabled:options.cycleEnabled ?? false,default_sequence:[],default_scheduled_messages:[]},
    // A stale server setting must never re-enable a browser clock.
    runtime_prompts:{enable_runtime_time_context:true},
    frontend:{chat_stream_idle_timeout_seconds:30,agent_stream_idle_timeout_seconds:options.agentIdleTimeoutSeconds ?? 30,cycle_stream_idle_timeout_seconds:30},
    webUI:{components:{page_header:{display:true,text_title:'Text route',vision_title:'Vision route'},message_templates:{items:['Route template']}},skin:{id:'default'}},
    ...(modelType === 'vision' ? {vision:{enabled:true,max_image_size:10485760,supported_formats:'png,jpg',max_image_tokens:1000,camera_max_dimension:1024,capture_dimension:1280}} : {}),
  };
  if (options.toolConfigurationVersion === 2) Object.assign(config.agent, {
    tool_configuration_schema_version:2,tool_catalog_revision:'route-combined',
    tool_configuration:{schema_version:2,catalog_revision:'route-combined',tools:config.agent.business_tool_catalog,defaults:config.agent.default_profile_tools,
      mcp_servers:[{name:'rea',transport:'stdio',available:true,tool_count:229,catalog_revision:'rea-r1',exposure_mode:'progressive'},
        {name:'offline',transport:'stdio',available:false,tool_count:null,catalog_revision:'',exposure_mode:'progressive',reason_code:'startup_failed',reason:'Fixture startup unavailable'}],
      default_profile_mcp_servers:{manager_agent:[],basic_agent:[]}},
  });
  if (options.malformedToolConfig) Object.assign(config.agent,{tool_configuration_schema_version:1});
  const originalGlobals = new Map<string,PropertyDescriptor|undefined>();
  const setGlobal = (key:string,value:unknown) => {originalGlobals.set(key,Object.getOwnPropertyDescriptor(globalThis,key));Object.defineProperty(globalThis,key,{configurable:true,writable:true,value});};
  const pageDocument = Object.assign(new EventTarget(), {visibilityState:'visible',activeElement:null,body:new HostElement('body'),documentElement:new HostElement('html'),hasFocus:()=>true,querySelector:()=>null,querySelectorAll:()=>[],createElement:(type:string)=>new HostElement(type)});
  const timers = new Set<ReturnType<typeof setTimeout>>();
  const intervals = new Map<number,{callback:()=>void;ms:number}>();
  let intervalId = 0;
  const browser = Object.assign(new EventTarget(), {localStorage,sessionStorage:localStorage,location:{protocol:'http:',hostname:'localhost',host:'localhost:3000',port:'3000',href:'http://localhost:3000'+(pageMode==='vision'?'/vision':'/'),reload() {}},innerWidth:1024,innerHeight:768,matchMedia:()=>({matches:false,addEventListener() {},removeEventListener() {}}),setInterval:(callback:()=>void,ms:number)=>{intervals.set(++intervalId,{callback,ms});return intervalId;},clearInterval:(id:number)=>intervals.delete(id),setTimeout:(callback:()=>void,ms:number)=>{const timer=setTimeout(callback,ms);timers.add(timer);return timer;},clearTimeout:(timer:ReturnType<typeof setTimeout>)=>{clearTimeout(timer);timers.delete(timer);},confirm:()=>false});
  setGlobal('window',browser);setGlobal('document',pageDocument);setGlobal('localStorage',localStorage);setGlobal('sessionStorage',localStorage);
  setGlobal('navigator',{mediaDevices:{getUserMedia:async()=>{mediaCalls++;throw new Error('Route test must not access media');},enumerateDevices:async()=>{mediaCalls++;return [];}}});
  setGlobal('HTMLElement',HostElement);setGlobal('Element',HostElement);setGlobal('getComputedStyle',(node:any)=>({overflowY:node.style.overflowY??'visible'}));
  setGlobal('requestAnimationFrame',(callback:()=>void)=>{callback();return 1;});setGlobal('cancelAnimationFrame',()=>{});
  currentRouter = {prefetch:(path:string)=>navigation.push(`prefetch:${path}`),replace:(path:string)=>navigation.push(`replace:${path}`),push:(path:string)=>navigation.push(`push:${path}`)};
  const json = (value:unknown) => new Response(JSON.stringify(value),{status:200,headers:{'Content-Type':'application/json'}});
  const sessionSequences=new Map<string,number>();
  const sessionTurns=new Map<string,number>();
  let requestCount = 0;
  let releaseAcceptance: (() => void) | undefined;
  let holdResponses = false;
  const held: {controller:ReadableStreamDefaultController,body:any,agent:boolean,index:number,nextSequence:number}[] = [];
  const compactStreams: ReadableStreamDefaultController[] = [];
  const deleted: string[] = [];
  let cycleStream: ReadableStreamDefaultController | undefined;
  let cycleRunId: string | undefined;
  let cycleSequence = 0;
  const emitCycle = (event:any) => cycleStream!.enqueue(new TextEncoder().encode(`data: ${JSON.stringify({...event,cycle_run_id:cycleRunId,event_sequence:++cycleSequence,request_fingerprint:'cycle-fingerprint'})}\n\n`));
  let recoveryFetches=0;
  let recoverySignal:AbortSignal|null|undefined;
  let recoveryStream:ReadableStreamDefaultController|undefined;
  let recoverySequence=0;
  let latestAutomationImage: string | undefined;
  const emitRecovered=(payload:any)=>{if(options.missingRecoveryRequestId) delete payload.request_id;recoveryStream!.enqueue(new TextEncoder().encode(`data: ${JSON.stringify({...payload,event_sequence:++recoverySequence})}\n\n`));};
  const responseFor = (body:any,agent:boolean,signal?:AbortSignal|null) => {
    const index = ++requestCount;
    const turnIndex = (sessionTurns.get(body.session_id) ?? 0) + 1;
    sessionTurns.set(body.session_id, turnIndex);
    const sequenceBase=sessionSequences.get(body.session_id)??0;
    const requestAccepted = {event_sequence:1,type:'request_accepted',request_id:body.request_id,session_id:body.session_id,status:'accepted',...(agent&&body.tool_configuration?{tool_configuration:{...body.tool_configuration,locked:true,fingerprint:'route-fingerprint',...(body.tool_configuration.schema_version===2?{mcp_catalog_revisions:Object.fromEntries([...body.tool_configuration.manager_agent_mcp_servers,...body.tool_configuration.basic_agent_mcp_servers].map((name:string)=>[name,'rea-r1']))}:{})}}:{})};
    accepted.push(requestAccepted);
    const answer = `Visible answer ${index}`;
    const userContent = agent ? body.message : body.messages.at(-1).content;
    const payloads = [
      requestAccepted,
      {event_sequence:2,type:'timeline_event',event:{
        kind:'turn_started',session_id:body.session_id,turn_index:turnIndex,images:[],
        user_content:typeof userContent === 'string' ? userContent : userContent.filter((part:any)=>part.type==='text').map((part:any)=>part.text).join(''),
        mode:agent?'tool_calling':'chat',
        ...(!agent && {message_id:`chat:${body.session_id}:${turnIndex}:assistant`,
          history_start_ref:body.chat_history_start_ref ?? `chat:${body.session_id}:${turnIndex}:user`}),
      }},
      agent ? {event_sequence:3,type:'content',content:answer}
        : {event_sequence:3,type:'timeline_event',event:{kind:'message_delta',source:'chat',display:'chat_bubble',text:answer,partial:true}},
      {event_sequence:4,type:'done',session_id:body.session_id},
    ];
    for(const payload of payloads)payload.event_sequence+=sequenceBase;
    sessionSequences.set(body.session_id,sequenceBase+payloads.length);
    return new Response(new ReadableStream({start(controller){
      if(holdResponses){
        const initial=payloads.slice(0,-1);
        for(const payload of initial){
          const output=payload.type==='content'?{...payload,content:`Partial answer ${index}`}:payload.type==='timeline_event'&&payload.event.kind==='message_delta'?{...payload,event:{...payload.event,text:`Partial answer ${index}`}}:payload;
          controller.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(output)}\n\n`));
        }
        held.push({controller,body,agent,index,nextSequence:sequenceBase+payloads.length});
        if(options.abortAware) signal?.addEventListener('abort',()=>controller.error(signal.reason ?? new DOMException('Aborted','AbortError')),{once:true});
      }else{for(const payload of payloads)controller.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(payload)}\n\n`));controller.close();}
    }}),{status:200,headers:{'Content-Type':'text/event-stream'}});
  };
  setGlobal('fetch',async(input:string|URL|Request,init?:RequestInit)=>{
    const path=new URL(String(input),'http://localhost').pathname.replace(/^\/api\/backend/, '');
    network.push(path);
    const authStatus=()=>({authenticated:authorized,client_ip:options.localAdmin?'127.0.0.1':'192.168.1.30',method:authorized?(options.allowlist||options.localAdmin?'allowlist':'token'):null,expires_at:authorized&&!options.allowlist&&!options.localAdmin?2000000000:null,account_id:authorized&&!options.allowlist&&!options.localAdmin?accountId:null,...(options.allowlistReason!==undefined||options.localAdmin?{allowlist_reason:authorized?(options.localAdmin?'local':options.allowlistReason):null}:{})});
    if(path==='/auth/status'){if(options.statusDenied)return new Response('{}',{status:403});if(options.statusFailure)throw new Error('offline');return json(authStatus());}
    if(path==='/auth/login'){authRequests.push({path,body:JSON.parse(String(init?.body))});if(options.loginFailure)return new Response('{}',{status:401});accountId=JSON.parse(String(init?.body)).id;authorized=true;return json(authStatus());}
    if(path==='/auth/logout'){if(options.logoutFailure)throw new Error('offline');authorized=Boolean(options.allowlist);return json(authStatus());}
    if(!authorized)return new Response(JSON.stringify({error:'authentication_required'}),{status:401});
    if(path==='/config')return json(config);
    if(path==='/health')return json({status:'ok'});
    if(path==='/v1/models')return json({data:[{id:'Route Qwen'}]});
    if(/^\/v1\/session\/[^/]+\/events$/.test(path)){
      recoveryFetches++; recoverySignal=init?.signal;
      if(recoveryFetches===1 && options.recoveryFailure==='404') return new Response('{}',{status:404});
      if(recoveryFetches===1 && options.recoveryFailure==='transient') throw new Error('Recovery transport offline');
      recoverySequence=0;
      return new Response(new ReadableStream({start(controller){
        recoveryStream=controller;
        sessionTurns.set(recoveredSessionId, options.recoverEndsWithManualCompact ? 1 : 2);
        if (options.recoverEndsWithManualCompact) {
          if (!options.missingRecoveryRequestId) emitRecovered({type:'request_accepted',request_id:'recovered-completed-request',session_id:recoveredSessionId,status:'accepted'});
          emitRecovered({type: 'timeline_event', event: {
            kind: 'turn_started', source: 'chat', session_id: recoveredSessionId, turn_index: 1,
            user_content: 'Recovered task 1', images: [], mode: recoveredIsAgent ? 'tool_calling' : 'chat',
          }});
          emitRecovered(recoveredIsAgent
            ? {type:'content',content:'Recovered answer 1'}
            : {type:'timeline_event',event:{kind:'message_delta',source:'chat',display:'chat_bubble',text:'Recovered answer 1',partial:true}});
          emitRecovered({type:'done',request_id:'recovered-completed-request',session_id:recoveredSessionId});
          emitRecovered({type:'timeline_event',event:{
            kind:'compact_started',summary_message_id:'manual-compact-recovered',
            trigger:'manual',mode:recoveredIsAgent?'agent':'chat',
          }});
          emitRecovered({type:'timeline_event',event:{
            kind:'compact_completed',summary_message_id:'manual-compact-recovered',
            trigger:'manual',mode:recoveredIsAgent?'agent':'chat',
            text:'Recovered manual compact summary',partial:false,metadata:{summary_tokens:12},
          }});
          sessionSequences.set(recoveredSessionId,recoverySequence);
          controller.close();
          return;
        }
        for(const [index,requestId] of [[1,'recovered-completed-request'],[2,recoveredRequestId]] as const){
          if (!options.missingRecoveryRequestId) emitRecovered({type:'request_accepted',request_id:requestId,session_id:recoveredSessionId,status:'accepted',...(recoveredIsAgent&&options.recoveredToolConfiguration?{tool_configuration:options.recoveredToolConfiguration}:{})});
          const automationImage = index === 2 ? latestAutomationImage : undefined;
          emitRecovered({type: 'timeline_event', event: {
            kind: 'turn_started',
            source: 'chat',
            session_id: recoveredSessionId,
            turn_index: index,
            user_content: `Recovered task ${index}`,
            images: automationImage ? [automationImage] : [],
            mode: recoveredIsAgent ? 'tool_calling' : 'chat',
            ...(automationImage ? {historical_image_omission: true, vision_automation_manual_image_count: 0} : {}),
          }});
          emitRecovered(recoveredIsAgent?{type:'content',content:`Recovered answer ${index}`}:{type:'timeline_event',event:{kind:'message_delta',source:'chat',display:'chat_bubble',text:`Recovered answer ${index}`,partial:true}});
          if(index===1)emitRecovered({type:'done',request_id:requestId,session_id:recoveredSessionId});
        }
        sessionSequences.set(recoveredSessionId,recoverySequence);
      }}),{status:200,headers:{'Content-Type':'text/event-stream'}});
    }

    if(path==='/v1/cycle/start'&&options.cycleStartUnauthorized){authorized=false;return new Response(JSON.stringify({error:'authentication_required'}),{status:401});}
    if (path === '/v1/cycle/start' && init?.method === 'POST') {
      const body = JSON.parse(String(init.body));
      calls.push({path,body,signal:init.signal});
      cycleRunId = body.cycle_run_id;
      return new Response(new ReadableStream({start(controller) {cycleStream=controller;emitCycle({type:'cycle_started'});}}), {status:200,headers:{'Content-Type':'text/event-stream'}});
    }
    if (path === '/v1/cycle/stop' && init?.method === 'POST') {
      calls.push({path,body:JSON.parse(String(init.body)),signal:init.signal});
      emitCycle({type:'cycle_stopped'});cycleStream!.close();return json({status:'stopped'});
    }
    if(path.startsWith('/v1/request-status/')){const id=decodeURIComponent(path.split('/').at(-1)!);statuses.push(id);return json({request_id:id,status:'terminal'});}
    if(init?.method==='DELETE'&&path.startsWith('/v1/session/')){deleted.push(path);return json({status:'deleted'});}
    if(init?.method==='POST'){const body=JSON.parse(String(init.body));calls.push({path,body,signal:init.signal});if(path==='/v1/agent/chat'||path==='/v1/chat/completions') {
      if(options.toolRejection){const code=options.toolRejection;options.toolRejection=undefined;return new Response(JSON.stringify({detail:{code,message:'Tool configuration rejected'}}),{status:409});}
      if(rejectNextSend){rejectNextSend=false;authorized=false;return new Response(JSON.stringify({error:'authentication_required'}),{status:401});}
      if (options.delayAcceptance) return await new Promise<Response>(resolve => {releaseAcceptance=()=>resolve(responseFor(body,path==='/v1/agent/chat',init.signal));});
      return responseFor(body,path==='/v1/agent/chat',init.signal);
    }if(path==='/v1/compact/run'){
      return new Response(new ReadableStream({start(controller){compactStreams.push(controller);}}), {status:200,headers:{'Content-Type':'text/event-stream'}});
    }if(path==='/v1/agent/stop'||path==='/v1/chat/stop'){
      if(options.stopPayloadError){const entry=held[0];entry.controller.enqueue(new TextEncoder().encode(`data: ${JSON.stringify({event_sequence:entry.nextSequence++,type:'error',error:'Agent execution interrupted'})}\n\n`));await turn();}
      return options.stopRejected ? new Response('{}',{status:502}) : json({status:'stopped'});
    }}
    throw new Error(`Unexpected route network I/O: ${path}`);
  });
  const page = React.createElement(pageMode==='text'?TextRoute:VisionRoute);
  const renderer = createRouteRenderer(AccessGate ? React.createElement(AccessGate,null,page) : page);
  t.after(async()=>{if(releaseAcceptance){const release=releaseAcceptance;releaseAcceptance=undefined;release();for(let i=0;i<8;i++){await turn();renderer.flush();}}renderer.unmount();await turn();for(const timer of timers)clearTimeout(timer);for(const[key,descriptor]of originalGlobals){if(descriptor)Object.defineProperty(globalThis,key,descriptor);else Reflect.deleteProperty(globalThis,key);}});
  const settle = async()=>{for(let i=0;i<8;i++){await turn();renderer.flush();}};
  const text = ()=>renderer.container.children.map(renderer.text).join('');
  const submit = async(value:string)=>{const input=renderer.findOne((node:any)=>node.type==='textarea'&&String(node.props.className).includes('chat-input-textarea'));renderer.act(()=>input.props.onChange({target:{value,selectionStart:value.length}}));renderer.click(renderer.findOne((node:any)=>node.type==='button'&&node.props['aria-label']==='发送'));await settle();};
  const submitKeyboard = async (value:string) => {
    const input = () => renderer.findOne((node:any) => node.type === 'textarea' && String(node.props.className).includes('chat-input-textarea'));
    renderer.act(() => input().props.onChange({target:{value,selectionStart:value.length}}));
    renderer.act(() => input().props.onKeyDown({key:'Enter',shiftKey:false,ctrlKey:false,metaKey:false,nativeEvent:{isComposing:false},preventDefault(){}}));
    await settle();
  };
  return {renderer,settle,submit,submitKeyboard,text,calls,network,authRequests,rejectNextSend:()=>{rejectNextSend=true;},
    emitCompact:(index:number,event:object)=>compactStreams[index].enqueue(new TextEncoder().encode(`data: ${JSON.stringify(event)}\n\n`)),
    closeCompact:(index:number)=>compactStreams[index].close(),
    fillAccount:(value='12345678-1234-5678-9abc-1234567890ab')=>{renderer.act(()=>renderer.findOne((node:any)=>node.type==='input'&&node.props.name==='access-id').props.onChange({target:{value}}));},
    openAdvanced:async()=>{renderer.click(renderer.findOne((node:any)=>node.type==='button'&&node.props['aria-label']==='设置'));renderer.click(renderer.findOne((node:any)=>node.type==='button'&&renderer.text(node)==='高级设置'));await settle();},
    openAccount:async()=>{renderer.click(renderer.findOne((node:any)=>node.type==='button'&&node.props['aria-label']==='设置'));renderer.click(renderer.findOne((node:any)=>node.type==='button'&&renderer.text(node)==='帐号信息'));await settle();},
    expireByPoll:async()=>{authorized=false;for(const interval of intervals.values())if(interval.ms===15000)interval.callback();await settle();},
    revoke:async()=>{authorized=false;await require('../access-security.ts').fetchAccessStatus();await settle();},
    requestUnauthorized:async()=>{authorized=false;await require('../../lib/api.ts').llmClient.healthCheck().catch(()=>{});await settle();},recoveredSessionId,recoveredRequestId,
    restore: async ({latestAutomationImage: image}: {latestAutomationImage?: string} = {}) => {
      latestAutomationImage = image;
      renderer.click(renderer.findOne((node: any) => node.type === 'button' && renderer.text(node) === '恢复运行中的任务'));
      await settle();
    },
    changeMode:async()=>{renderer.click(renderer.findOne((node:any)=>node.type==='button'&&node.props['aria-label']==='设置'));renderer.click(renderer.findOne((node:any)=>node.type==='button'&&renderer.text(node)==='高级设置'));const toggle=renderer.findOne((node:any)=>node.type==='input'&&node.props.type==='checkbox');renderer.act(()=>toggle.props.onChange({target:{checked:!agentMode}}));renderer.click(renderer.findOne((node:any)=>node.type==='button'&&renderer.text(node)==='确认'));await settle();},
    releaseAcceptance:()=>{assert.ok(releaseAcceptance);const release=releaseAcceptance;releaseAcceptance=undefined;release();},
    recoveryFetches:()=>recoveryFetches,recoverySignal:()=>recoverySignal,
    finishRecovery:(content:string)=>{emitRecovered(recoveredIsAgent?{type:'content',content}:{type:'timeline_event',event:{kind:'message_delta',source:'chat',display:'chat_bubble',text:content,partial:true}});emitRecovered({type:'done',request_id:recoveredRequestId,session_id:recoveredSessionId});recoveryStream!.close();},
    closeRecoveryPrematurely:()=>{recoveryStream!.close();},
    emitRecoveredDomain:emitRecovered,
    emitHistoricalTerminal:()=>emitRecovered({type:'done',request_id:'recovered-completed-request',session_id:recoveredSessionId}),
    pageHide:()=>browser.dispatchEvent(new Event('pagehide')),
    unmount:()=>renderer.unmount(),
    openCycle:async()=>{
      renderer.click(renderer.findOne((node:any)=>node.type==='button'&&node.props['aria-label']==='展开输入操作'));
      renderer.click(renderer.findOne((node:any)=>node.type==='button'&&renderer.text(node)==='编程循环'));
      await settle();
    },
    startCycle:async()=>{renderer.click(renderer.findOne((node:any)=>node.type==='button'&&renderer.text(node)==='Start'));await settle();},
    closeCycleStream:()=>cycleStream!.close(),
    advanceScheduledCycle:()=>emitCycle({type:'step_begin',track:'scheduled',step_type:'message',schedule_id:'schedule-1',occurrence_index:1,detail:{message:'Scheduled delivery'}}),
    accepted,statuses,storage,navigation,deleted,mediaCalls:()=>mediaCalls,
    holdResponses(){holdResponses=true;},
    failHeld(index:number,error:Error){held[index].controller.error(error);},
    emitHeld(index:number,payload:any){const entry=held[index];entry.controller.enqueue(new TextEncoder().encode(`data: ${JSON.stringify({...payload,event_sequence:entry.nextSequence++})}\n\n`));},
    finishHeld(index:number,content:string){const entry=held[index];assert.ok(entry);const payloads=[entry.agent?{event_sequence:entry.nextSequence,type:'content',content}:{event_sequence:entry.nextSequence,type:'timeline_event',event:{kind:'message_delta',source:'chat',display:'chat_bubble',text:content,partial:true}},{event_sequence:entry.nextSequence+1,type:'done',session_id:entry.body.session_id}];for(const payload of payloads)entry.controller.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(payload)}\n\n`));entry.controller.close();},
  };
}

