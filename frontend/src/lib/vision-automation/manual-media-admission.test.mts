import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {fileURLToPath} from 'node:url';
import test, {type TestContext} from 'node:test';
const require = createRequire(import.meta.url);
const {installTask6TypeScriptHook} = require('./react-component-renderer.cjs');
installTask6TypeScriptHook(fileURLToPath(new URL('../../../', import.meta.url)));
const React = require('react');
const {HostElement, createRouteRenderer} = require('../conversation/route-renderer.cjs');
const security = require('../access-security.ts');
const CameraCapture = require('../../components/CameraCapture.tsx').default;
const ImageUploader = require('../../components/ImageUploader.tsx').default;
const {browserMediaSourceRegistry} = require('./media-source-registry.ts');
const tick = () => new Promise<void>(resolve => setImmediate(resolve));

// Mount the actual components, HTTP client and admission store. Only native
// browser media/canvas/FileReader and the network are substituted. Removing any
// post-await admission/lifetime check must let a stale draft or request escape.
async function harness(t: TestContext, camera: boolean, autoStart = true) {
  const originals = new Map<string, PropertyDescriptor | undefined>();
  const setGlobal = (key: string, value: unknown) => {
    originals.set(key, Object.getOwnPropertyDescriptor(globalThis, key));
    Object.defineProperty(globalThis, key, {configurable:true, writable:true, value});
  };
  let authorized = true;
  const imageResolvers: Array<(response: Response) => void> = [];
  let holdNextImage = false;
  let finishBlob: (() => void) | undefined;
  let delayBlob = false;
  let fallbackReads = 0;
  const pendingReaders: any[] = [];
  let requests = 0;
  const captures: string[] = [];
  let images: string[] = [];
  const streams: Array<{active:boolean;stopCount:number;getTracks:()=>unknown[];getVideoTracks:()=>unknown[]}> = [];
  const newStream = () => {
    const stream={active:true,stopCount:0,getTracks:()=>[track],getVideoTracks:()=>[track]};
    // Native stop() changes active state without dispatching an ended event.
    const track={stop(){stream.active=false;stream.stopCount++;},addEventListener(){},removeEventListener(){}};
    return stream;
  };
  let deferCamera = false, deferEnumeration = false;
  const pendingCameras: Array<{resolve:(value:unknown)=>void;reject:(error:unknown)=>void}> = [];
  const pendingEnumerations: Array<(value:unknown[])=>void> = [];
  const cameraDevices=[{kind:'videoinput', deviceId:'manual-camera',label:'Test camera',groupId:''}];
  setGlobal('navigator', {mediaDevices:{getUserMedia:async(constraints:any)=>{
    if(!constraints.video.deviceId)return newStream();
    const stream=newStream();streams.push(stream);
    if(deferCamera){deferCamera=false;return new Promise((resolve,reject)=>pendingCameras.push({resolve:()=>resolve(stream),reject}));}
    return stream;
  }, enumerateDevices:async()=>{
    if(deferEnumeration){deferEnumeration=false;return new Promise(resolve=>pendingEnumerations.push(resolve));}
    return cameraDevices;
  }}});
  setGlobal('document', {querySelector:()=>({videoWidth:640,videoHeight:480})});
  setGlobal('window', {isSecureContext:true});
  setGlobal('FileReader', class {
    result = 'data:image/jpeg;base64,ZmFsbGJhY2s=';
    onload?: () => void;
    readAsDataURL() {fallbackReads++;pendingReaders.push(this);}
  });
  setGlobal('fetch', async(input: RequestInfo | URL) => {
    if (String(input).endsWith('/auth/status')) return Response.json({authenticated:authorized,client_ip:'192.168.1.30',method:authorized?'token':null,expires_at:authorized?2000000000:null});
    assert.equal(String(input), '/api/backend/v1/process-image-binary');
    requests++;
    if (requests === 1 || holdNextImage) {holdNextImage=false;return new Promise<Response>(resolve => {imageResolvers.push(resolve);});}
    return Response.json({image:'data:image/jpeg;base64,bmV4dA=='});
  });
  const methods = ['getContext','toBlob','toDataURL','play'] as const;
  const originalMethods = methods.map(name=>[name,Object.getOwnPropertyDescriptor(HostElement.prototype,name)] as const);
  HostElement.prototype.getContext = () => ({drawImage() {}});
  HostElement.prototype.toBlob = (callback: (blob: Blob)=>void) => {
    const done = () => callback(new Blob(['image'], {type:'image/jpeg'}));
    if (delayBlob) finishBlob = done; else done();
  };
  HostElement.prototype.toDataURL = () => 'data:image/jpeg;base64,ZmFsbGJhY2s=';
  HostElement.prototype.play = async() => {};
  t.mock.method(console, 'warn', ()=>{});
  await security.fetchAccessStatus();
  function Uploader() {
    const [value, setValue] = React.useState([]);
    images = value;
    return React.createElement(ImageUploader, {images:value,onImagesChange:setValue});
  }
  const renderer = createRouteRenderer(camera ? React.createElement(CameraCapture,{onCapture:(value:string)=>captures.push(value)}) : React.createElement(Uploader));
  const settle = async() => {for (let i=0;i<5;i++) {await tick();renderer.flush();}};
  t.after(async()=>{
    renderer.unmount();browserMediaSourceRegistry.releaseOwner('manual-photo');browserMediaSourceRegistry.clearDeviceCache();await tick();
    for(const [name,descriptor] of originalMethods) {if(descriptor)Object.defineProperty(HostElement.prototype,name,descriptor);else delete HostElement.prototype[name];}
    for(const [key,descriptor] of originals) {if(descriptor)Object.defineProperty(globalThis,key,descriptor);else Reflect.deleteProperty(globalThis,key);}
  });
  await settle();
  if (camera && autoStart) {
    renderer.click(renderer.findOne((node:any)=>node.type==='button' && renderer.text(node).includes('开启摄像头')));
    await settle();
  }
  return {
    renderer, settle, captures, streams,
    preview:()=>renderer.findOne((node:any)=>node.type==='video').srcObject,
    startCamera:async()=>{renderer.click(renderer.findOne((node:any)=>node.type==='button' && renderer.text(node).includes('开启摄像头')));await settle();},
    deferCamera:()=>{deferCamera=true;},
    finishCamera:(index:number,success=true)=>success?pendingCameras[index].resolve(undefined):pendingCameras[index].reject(new DOMException('old permission denied','NotAllowedError')),
    refresh:async(hold=false)=>{deferEnumeration=hold;renderer.click(renderer.findOne((node:any)=>node.type==='button'&&renderer.text(node).includes('刷新设备列表')));await settle();},
    finishEnumeration:(index:number)=>pendingEnumerations[index](cameraDevices),
    holdNextImage:()=>{holdNextImage=true;},
    async deny(){authorized=false;await security.fetchAccessStatus();await settle();},
    async relogin(){authorized=true;await security.fetchAccessStatus();await settle();},
    images:()=>images, requests:()=>requests, fallbackReads:()=>fallbackReads,
    async authLossAndRelogin() {authorized=false;await security.fetchAccessStatus();authorized=true;await security.fetchAccessStatus();},
    async start(holdBlob=false) {
      delayBlob=holdBlob;
      if(camera)renderer.click(renderer.findOne((node:any)=>node.type==='button' && node.props.title==='点击拍照'));
      else renderer.act(()=>renderer.findOne((node:any)=>node.type==='input' && node.props.type==='file').props.onChange({target:{files:[new File(['one'],'one.jpg'),new File(['two'],'two.jpg')]}}));
      await settle();
    },
    finish(success=true,index=0) {imageResolvers[index](success?Response.json({image:'data:image/jpeg;base64,b2xk'}):new Response('{}',{status:500}));},
    finishBlob:()=>finishBlob!(),
    finishRead:()=>pendingReaders[0].onload(),
  };
}

for (const camera of [false,true]) for (const success of [true,false]) test(`${camera?'manual photo':'upload'} pending ${success?'success':'failure'} cannot complete after auth loss and relogin`, async t=>{
  const h=await harness(t,camera);await h.start();assert.equal(h.requests(),1);
  await h.authLossAndRelogin();h.finish(success);await h.settle();
  assert.deepEqual(h.captures,[]);assert.deepEqual(h.images(),[]);
  assert.equal(h.fallbackReads(),0);assert.equal(h.requests(),1);
});
for (const camera of [false,true]) test(`${camera?'manual photo':'upload'} pending completion cannot escape after component unmount`,async t=>{
  const h=await harness(t,camera);await h.start();h.renderer.unmount();h.finish();await h.settle();
  assert.deepEqual(h.captures,[]);assert.deepEqual(h.images(),[]);assert.equal(h.requests(),1);
});
test('manual photo canvas conversion invalidated by auth loss never sends the stale file',async t=>{
  const h=await harness(t,true);await h.start(true);assert.equal(h.requests(),0);
  await h.authLossAndRelogin();h.finishBlob();await h.settle();
  assert.equal(h.requests(),0);assert.deepEqual(h.captures,[]);
});
test('upload fallback already reading at auth loss cannot append or continue to the next file',async t=>{
  const h=await harness(t,false);await h.start();h.finish(false);await h.settle();assert.equal(h.fallbackReads(),1);
  await h.authLossAndRelogin();h.finishRead();await h.settle();
  assert.deepEqual(h.images(),[]);assert.equal(h.requests(),1);
});
for (const camera of [false,true]) test(`${camera?'manual photo':'upload'} ordinary completion still appends media`,async t=>{
  const h=await harness(t,camera);await h.start();h.finish();await h.settle();
  if(camera)assert.deepEqual(h.captures,['data:image/jpeg;base64,b2xk']);
  else assert.deepEqual(h.images(),['data:image/jpeg;base64,b2xk','data:image/jpeg;base64,bmV4dA==']);
});
test('a new explicit upload after relogin is accepted while the old operation stays discarded',async t=>{
  const h=await harness(t,false);await h.start();await h.authLossAndRelogin();h.finish();await h.settle();
  assert.deepEqual(h.images(),[]);
  await h.start();
  assert.deepEqual(h.images(),['data:image/jpeg;base64,bmV4dA==','data:image/jpeg;base64,bmV4dA==']);
  assert.equal(h.requests(),3);
});
for (const camera of [false,true]) test(`${camera?'manual photo':'upload'} remains valid through a successful admission recheck`,async t=>{
  const h=await harness(t,camera);await h.start();await security.fetchAccessStatus();h.finish();await h.settle();
  if(camera)assert.deepEqual(h.captures,['data:image/jpeg;base64,b2xk']);
  else assert.deepEqual(h.images(),['data:image/jpeg;base64,b2xk','data:image/jpeg;base64,bmV4dA==']);
});


test('mounted camera clears its stopped preview on denial and reacquires only on explicit Start after relogin',async t=>{
  const h=await harness(t,true);const first=h.streams[0];assert.equal(h.preview(),first);assert.equal(first.active,true);
  await h.deny();assert.equal(first.active,false);assert.equal(h.preview(),null);
  assert.equal(h.renderer.findAll((node:any)=>node.type==='button'&&node.props.title==='点击拍照').length,0);
  await h.relogin();assert.equal(h.streams.length,1);assert.equal(h.preview(),null);
  await h.startCamera();assert.equal(h.streams.length,2);assert.equal(h.preview(),h.streams[1]);assert.equal(h.streams[1].active,true);
});
for(const success of [true,false])test(`old pending camera ${success?'stream':'error'} cannot replace or release a fresh explicit lease after relogin`,async t=>{
  const h=await harness(t,true,false);h.deferCamera();await h.startCamera();assert.equal(h.streams.length,1);
  await h.deny();await h.relogin();assert.equal(h.streams.length,1);
  await h.startCamera();const fresh=h.streams[1];assert.equal(h.preview(),fresh);
  h.finishCamera(0,success);await h.settle();assert.equal(h.preview(),fresh);assert.equal(fresh.active,true);assert.equal(fresh.stopCount,0);
  assert.equal(browserMediaSourceRegistry.getLeasedStream('camera:manual-camera','manual-photo'),fresh);
  assert.equal(h.renderer.findAll((node:any)=>node.type==='button'&&h.renderer.text(node)==='重试').length,0);
  if(success)assert.equal(h.streams[0].active,false);
});
test('stale camera enumeration after relogin cannot clear the refreshed device list or fresh preview',async t=>{
  const h=await harness(t,true);await h.refresh(true);await h.deny();await h.relogin();
  // The previous devices remain available for an explicit start; reauth never starts hardware.
  await h.startCamera();const fresh=h.streams[1];assert.equal(h.preview(),fresh);
  h.finishEnumeration(0);await h.settle();assert.equal(h.preview(),fresh);assert.equal(fresh.active,true);
});
test('an old capture finally cannot clear a new capture loading state after relogin',async t=>{
  const h=await harness(t,true);await h.start();await h.deny();await h.relogin();await h.startCamera();
  h.holdNextImage();await h.start();assert.equal(h.requests(),2);
  const captureButton=()=>h.renderer.findOne((node:any)=>node.type==='button'&&node.props.title==='处理中...');
  assert.equal(captureButton().props.disabled,true);h.finish();await h.settle();assert.equal(captureButton().props.disabled,true);assert.deepEqual(h.captures,[]);
  h.finish(true,1);await h.settle();assert.deepEqual(h.captures,['data:image/jpeg;base64,b2xk']);
});
