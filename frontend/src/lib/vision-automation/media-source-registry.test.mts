import assert from "node:assert/strict";
import { test } from "node:test";

import { MediaSourceRegistry } from "./media-source-registry.ts";

function fakeStream(id: string) {
  const listeners = new Map<string, Set<() => void>>();
  const track = {
    stopCount: 0,
    stop() {
      this.stopCount += 1;
    },
    addEventListener(type: string, listener: () => void) {
      const current = listeners.get(type) ?? new Set();
      current.add(listener);
      listeners.set(type, current);
    },
    removeEventListener(type: string, listener: () => void) {
      listeners.get(type)?.delete(listener);
    },
    emit(type: string) {
      listeners.get(type)?.forEach((listener) => listener());
    },
  };
  return {
    id,
    active: true,
    track,
    getTracks: () => [track],
  };
}

function cameraWithControls(
  capabilities: Record<string, string[]>,
  baseConstraints: MediaTrackConstraints = {},
  apply: (constraints: MediaTrackConstraints) => Promise<void> = async () => undefined,
) {
  const stream = fakeStream("controlled-camera");
  const requests: MediaTrackConstraints[] = [];
  Object.assign(stream.track, {
    readyState: "live",
    getCapabilities: () => capabilities,
    getConstraints: () => baseConstraints,
    async applyConstraints(constraints: MediaTrackConstraints) {
      requests.push(constraints);
      await apply(constraints);
    },
  });
  return { ...stream, requests, getVideoTracks: () => [stream.track] };
}

test("manual and automation owners share one configured camera and keep its capture constraints", async () => {
  const base = { deviceId: { exact: "a" }, width: { max: 1920 }, height: { max: 1080 } };
  const stream = cameraWithControls({
    focusMode: ["manual", "single-shot", "continuous"],
    exposureMode: ["manual", "continuous"],
    whiteBalanceMode: ["manual", "continuous"],
  }, base);
  const registry = new MediaSourceRegistry({ getUserMedia: async () => stream as unknown as MediaStream });
  const options = { deviceId: "a", width: 1920, height: 1080 };
  const [manual, automation] = await Promise.all([
    registry.acquireCamera({ ...options, ownerId: "manual" }),
    registry.acquireCamera({ ...options, ownerId: "automation" }),
  ]);
  assert.equal(manual.stream, automation.stream);
  assert.deepEqual(stream.requests, [
    { ...base, advanced: [{ focusMode: "continuous" }] },
    { ...base, advanced: [{ focusMode: "continuous", exposureMode: "continuous" }] },
    { ...base, advanced: [{ focusMode: "continuous", exposureMode: "continuous", whiteBalanceMode: "continuous" }] },
  ]);
  manual.release();
  automation.release();
});

test("unsupported and rejected camera modes do not block usable automatic controls", async () => {
  const stream = cameraWithControls({
    focusMode: ["none", "manual"],
    exposureMode: ["manual", "continuous"],
    whiteBalanceMode: ["manual", "single-shot"],
  }, {}, async (constraints) => {
    if (constraints.advanced?.some((part) => "exposureMode" in part)) {
      throw new DOMException("Exposure mode rejected", "OverconstrainedError");
    }
  });
  const registry = new MediaSourceRegistry({ getUserMedia: async () => stream as unknown as MediaStream });
  const lease = await registry.acquireCamera({ ownerId: "automation", deviceId: "a" });
  assert.deepEqual(stream.requests, [
    { advanced: [{ exposureMode: "continuous" }] },
    { advanced: [{ whiteBalanceMode: "single-shot" }] },
  ]);
  lease.release();
});

test("camera setup falls back to single-shot when continuous mode does not take effect", async () => {
  let focusMode = "manual";
  const stream = cameraWithControls({
    focusMode: ["manual", "continuous", "single-shot"],
    exposureMode: ["continuous"],
  }, {}, async (constraints) => {
    const requested = constraints.advanced?.[0] as { focusMode?: string };
    if (requested.focusMode === "single-shot") focusMode = requested.focusMode;
  });
  Object.assign(stream.track, { getSettings: () => ({ focusMode }) });
  const registry = new MediaSourceRegistry({ getUserMedia: async () => stream as unknown as MediaStream });
  const lease = await registry.acquireCamera({ ownerId: "manual", deviceId: "a" });
  assert.deepEqual(stream.requests, [
    { advanced: [{ focusMode: "continuous" }] },
    { advanced: [{ focusMode: "single-shot" }] },
    { advanced: [{ focusMode: "single-shot", exposureMode: "continuous" }] },
  ]);
  assert.equal(focusMode, "single-shot");
  lease.release();
});

test("Chromium's mixed constraints rejection falls back to applying image controls on the opened track", async () => {
  const base = { deviceId: { exact: "a" }, width: { max: 1280 } };
  const stream = cameraWithControls({
    exposureMode: ["continuous"],
    whiteBalanceMode: ["continuous"],
  }, base, async (constraints) => {
    if (constraints.deviceId) {
      // Older Chromium exposed OverconstrainedError without DOMException inheritance.
      throw { name: "OverconstrainedError", message: "Mixing ImageCapture and non-ImageCapture constraints is not currently supported" };
    }
  });
  const registry = new MediaSourceRegistry({ getUserMedia: async () => stream as unknown as MediaStream });
  const lease = await registry.acquireCamera({ ownerId: "manual", deviceId: "a", width: 1280 });
  assert.deepEqual(stream.requests, [
    { ...base, advanced: [{ exposureMode: "continuous" }] },
    { advanced: [{ exposureMode: "continuous" }] },
    { advanced: [{ exposureMode: "continuous", whiteBalanceMode: "continuous" }] },
  ]);
  lease.release();
});

test("destroying the registry stops a camera while its automatic controls are still settling", async () => {
  let started!: () => void;
  const commandStarted = new Promise<void>((resolve) => { started = resolve; });
  let completeApply!: () => void;
  const pendingApply = new Promise<void>((resolve) => { completeApply = resolve; });
  const stream = cameraWithControls({
    focusMode: ["continuous"],
    exposureMode: ["continuous"],
  }, {}, async () => {
    started();
    await pendingApply;
  });
  const registry = new MediaSourceRegistry({ getUserMedia: async () => stream as unknown as MediaStream });
  const acquisition = registry.acquireCamera({ ownerId: "manual", deviceId: "a" });
  const rejected = assert.rejects(acquisition, /generation/);
  await commandStarted;
  registry.destroy();
  assert.equal(stream.track.stopCount, 1);
  await rejected;
  completeApply();
  await Promise.resolve();
  assert.equal(stream.requests.length, 1);
});

test("closing the manual preview during camera setup preserves the automation owner", async () => {
  let started!: () => void;
  const commandStarted = new Promise<void>((resolve) => { started = resolve; });
  let completeApply!: () => void;
  const pendingApply = new Promise<void>((resolve) => { completeApply = resolve; });
  const stream = cameraWithControls({ focusMode: ["continuous"] }, {}, async () => {
    started();
    await pendingApply;
  });
  const registry = new MediaSourceRegistry({ getUserMedia: async () => stream as unknown as MediaStream });
  const manualSignal = new AbortController();
  const manual = registry.acquireCamera({ ownerId: "manual", deviceId: "a", signal: manualSignal.signal });
  const cancelled = assert.rejects(manual, /preview closed/);
  const automation = registry.acquireCamera({ ownerId: "automation", deviceId: "a" });
  await commandStarted;
  manualSignal.abort(new DOMException("preview closed", "AbortError"));
  assert.equal(stream.track.stopCount, 0);
  completeApply();
  await cancelled;
  const automationLease = await automation;
  assert.equal(registry.getLeasedStream("camera:a", "manual"), null);
  assert.equal(automationLease.stream, stream);
  automationLease.release();
  assert.equal(stream.track.stopCount, 1);
});

test("camera acquisition prefers the configured resolution within its caps", async () => {
  const requests: MediaStreamConstraints[] = [];
  const registry = new MediaSourceRegistry({
    getUserMedia: async (constraints) => {
      requests.push(constraints);
      return fakeStream("camera-1") as unknown as MediaStream;
    },
  });

  const lease = await registry.acquireCamera({
    ownerId: "automation",
    deviceId: "camera-1",
    width: 1920,
    height: 1080,
  });
  assert.deepEqual(requests, [{
    video: {
      deviceId: { exact: "camera-1" },
      width: { ideal: 1920, max: 1920 },
      height: { ideal: 1080, max: 1080 },
    },
    audio: false,
  }]);
  lease.release();
});

test("camera acquisition retries the same device when it cannot meet the size caps", async () => {
  const requests: MediaStreamConstraints[] = [];
  const stream = fakeStream("camera-a");
  const registry = new MediaSourceRegistry({
    getUserMedia: async (constraints) => {
      requests.push(constraints);
      if (requests.length === 1) throw new DOMException("unsupported resolution", "OverconstrainedError");
      return stream as unknown as MediaStream;
    },
  });
  const lease = await registry.acquireCamera({ ownerId: "manual", deviceId: "camera-a", width: 640, height: 640 });
  assert.equal(requests.length, 2);
  assert.deepEqual(requests[1], {video: {deviceId: {exact: "camera-a"}}, audio: false});
  lease.release();
});

test("two owners share one camera and only the final release stops its tracks", async () => {
  const stream = fakeStream("camera-1");
  let starts = 0;
  const registry = new MediaSourceRegistry({
    getUserMedia: async () => {
      starts += 1;
      return stream as unknown as MediaStream;
    },
  });

  const manual = await registry.acquireCamera({ ownerId: "manual", deviceId: "camera-1" });
  const automation = await registry.acquireCamera({ ownerId: "automation", deviceId: "camera-1" });
  assert.equal(starts, 1);
  assert.strictEqual(manual.stream, automation.stream);

  manual.release();
  manual.release();
  assert.equal(stream.track.stopCount, 0);
  assert.equal(registry.getLeasedStream("camera:camera-1", "automation"), automation.stream);
  automation.release();
  assert.equal(stream.track.stopCount, 1);
  registry.destroy();
  assert.equal(stream.track.stopCount, 1);
});

test("concurrent camera starts are deduplicated while preserving both owners", async () => {
  const stream = fakeStream("camera-1");
  let resolveStart!: (stream: MediaStream) => void;
  let starts = 0;
  const registry = new MediaSourceRegistry({
    getUserMedia: () => {
      starts += 1;
      return new Promise<MediaStream>((resolve) => {
        resolveStart = resolve;
      });
    },
  });
  const first = registry.acquireCamera({ ownerId: "manual", deviceId: "camera-1" });
  const second = registry.acquireCamera({ ownerId: "automation", deviceId: "camera-1" });
  assert.equal(starts, 1);
  resolveStart(stream as unknown as MediaStream);
  const [manual, automation] = await Promise.all([first, second]);
  manual.release();
  assert.equal(stream.track.stopCount, 0);
  automation.release();
  assert.equal(stream.track.stopCount, 1);
});

test("releasing one owner across devices never releases another owner", async () => {
  const streams = new Map([
    ["a", fakeStream("a")],
    ["b", fakeStream("b")],
  ]);
  const registry = new MediaSourceRegistry({
    getUserMedia: async (constraints) => {
      const deviceId = (constraints.video as MediaTrackConstraints).deviceId as ConstrainDOMStringParameters;
      return streams.get(String(deviceId.exact)) as unknown as MediaStream;
    },
  });
  await registry.acquireCamera({ ownerId: "manual", deviceId: "a" });
  await registry.acquireCamera({ ownerId: "automation", deviceId: "a" });
  await registry.acquireCamera({ ownerId: "manual", deviceId: "b" });

  registry.releaseOwner("manual");
  assert.equal(streams.get("a")!.track.stopCount, 0);
  assert.equal(streams.get("b")!.track.stopCount, 1);
  registry.releaseOwner("automation");
  assert.equal(streams.get("a")!.track.stopCount, 1);
});

test("display acquisition invokes the chooser callback synchronously in the direct call", async () => {
  const stream = fakeStream("display");
  let insideAcquireCall = true;
  let chooserCalledInside = false;
  const registry = new MediaSourceRegistry({
    getUserMedia: async () => {
      throw new Error("unused");
    },
  });
  const acquisition = registry.acquireDisplay({
    ownerId: "automation",
    requestDisplay: () => {
      chooserCalledInside = insideAcquireCall;
      return Promise.resolve(stream as unknown as MediaStream);
    },
  });
  insideAcquireCall = false;
  const lease = await acquisition;
  assert.equal(chooserCalledInside, true);
  assert.equal(lease.sourceKey, "display");
  lease.release();
  assert.equal(stream.track.stopCount, 1);
});

test("aborted acquisition cannot leak an unowned stream", async () => {
  const stream = fakeStream("camera-1");
  let resolveStart!: (stream: MediaStream) => void;
  const controller = new AbortController();
  const registry = new MediaSourceRegistry({
    getUserMedia: () => new Promise<MediaStream>((resolve) => {
      resolveStart = resolve;
    }),
  });
  const acquisition = registry.acquireCamera({
    ownerId: "automation",
    deviceId: "camera-1",
    signal: controller.signal,
  });
  controller.abort(new DOMException("cancelled", "AbortError"));
  resolveStart(stream as unknown as MediaStream);
  await assert.rejects(acquisition, /cancelled/);
  await Promise.resolve();
  assert.equal(stream.track.stopCount, 1);
});

test("one aborted pending owner cannot stop the stream before another pending owner leases it", async () => {
  const stream = fakeStream("camera-1");
  let resolveStart!: (stream: MediaStream) => void;
  const controller = new AbortController();
  const registry = new MediaSourceRegistry({
    getUserMedia: () => new Promise<MediaStream>((resolve) => {
      resolveStart = resolve;
    }),
  });
  const aborted = registry.acquireCamera({
    ownerId: "manual",
    deviceId: "camera-1",
    signal: controller.signal,
  });
  const active = registry.acquireCamera({
    ownerId: "automation",
    deviceId: "camera-1",
  });
  controller.abort(new DOMException("manual closed", "AbortError"));
  resolveStart(stream as unknown as MediaStream);

  await assert.rejects(aborted, /manual closed/);
  const lease = await active;
  assert.strictEqual(lease.stream, stream);
  assert.equal(stream.track.stopCount, 0);
  lease.release();
  assert.equal(stream.track.stopCount, 1);
});

test("aborting a pending display attempt lets Retry synchronously open a new chooser", async () => {
  const staleStream = fakeStream("stale-display");
  const retryStream = fakeStream("retry-display");
  const attempts: Array<(stream: MediaStream) => void> = [];
  const controller = new AbortController();
  const registry = new MediaSourceRegistry();
  let chooserCalls = 0;

  const requestDisplay = () => {
    chooserCalls += 1;
    return new Promise<MediaStream>((resolve) => attempts.push(resolve));
  };
  const stale = registry.acquireDisplay({
    ownerId: "automation",
    requestDisplay,
    signal: controller.signal,
  });
  assert.equal(chooserCalls, 1);

  controller.abort(new DOMException("task aborted", "AbortError"));
  const retry = registry.acquireDisplay({ ownerId: "automation", requestDisplay });
  assert.equal(chooserCalls, 2, "Retry must invoke getDisplayMedia in its direct call");

  attempts[1](retryStream as unknown as MediaStream);
  const retryLease = await retry;
  attempts[0](staleStream as unknown as MediaStream);
  await assert.rejects(stale, /aborted|generation/i);
  await Promise.resolve();

  assert.equal(staleStream.track.stopCount, 1);
  assert.equal(retryStream.track.stopCount, 0);
  assert.strictEqual(retryLease.stream, retryStream);
  retryLease.release();
  assert.equal(retryStream.track.stopCount, 1);
});

test("a camera refresh quarantines stale enumeration results", async () => {
  const enumerationResolvers: Array<(devices: MediaDeviceInfo[]) => void> = [];
  const registry = new MediaSourceRegistry({
    enumerateDevices: () => new Promise((resolve) => enumerationResolvers.push(resolve)),
  });
  const oldRequest = registry.enumerateCameraDevices(false);
  registry.clearDeviceCache();
  const refreshedRequest = registry.enumerateCameraDevices(false);
  assert.equal(enumerationResolvers.length, 2);

  enumerationResolvers[1]([{
    kind: "videoinput",
    deviceId: "fresh",
    label: "Fresh Camera",
  } as MediaDeviceInfo]);
  assert.deepEqual(await refreshedRequest, [{ deviceId: "fresh", label: "Fresh Camera" }]);

  enumerationResolvers[0]([{
    kind: "videoinput",
    deviceId: "stale",
    label: "Stale Camera",
  } as MediaDeviceInfo]);
  assert.deepEqual(await oldRequest, []);
  assert.deepEqual(await registry.enumerateCameraDevices(false), [{
    deviceId: "fresh",
    label: "Fresh Camera",
  }]);
});

test('a stale manual lease cannot release the reacquired owner on a shared stream', async () => {
  const stream = fakeStream('shared');
  const registry = new MediaSourceRegistry({getUserMedia: async () => stream as unknown as MediaStream});
  const automation = await registry.acquireCamera({ownerId: 'automation', deviceId: 'shared'});
  const stale = await registry.acquireCamera({ownerId: 'manual', deviceId: 'shared'});
  registry.releaseOwner('manual');
  const fresh = await registry.acquireCamera({ownerId: 'manual', deviceId: 'shared'});
  stale.release();
  assert.equal(registry.getLeasedStream('camera:shared', 'manual'), fresh.stream);
  fresh.release();
  assert.equal(stream.track.stopCount, 0);
  automation.release();
  assert.equal(stream.track.stopCount, 1);
});

test('discovery lists known cameras even if the default device cannot warm up', async () => {
  const registry = new MediaSourceRegistry({
    getUserMedia: async () => { throw new DOMException('default device unavailable', 'NotSupportedError'); },
    enumerateDevices: async () => [{kind: 'videoinput', deviceId: 'known', label: 'Known camera'} as MediaDeviceInfo],
  });
  assert.deepEqual(await registry.enumerateCameraDevices(), [{deviceId: 'known', label: 'Known camera'}]);
});

test("10,000 display Start and Abort attempts retain no owner attempt metadata", () => {
  const registry = new MediaSourceRegistry();
  let chooserCalls = 0;
  for (let index = 0; index < 10_000; index += 1) {
    const ownerId = `automation-${index}`;
    const controller = new AbortController();
    void registry.acquireDisplay({
      ownerId,
      signal: controller.signal,
      requestDisplay: () => {
        chooserCalls += 1;
        return new Promise<MediaStream>(() => undefined);
      },
    });
    controller.abort(new DOMException("soak abort", "AbortError"));
    registry.releaseOwner(ownerId);
  }

  assert.equal(chooserCalls, 10_000);
  assert.deepEqual(registry.diagnostics(), {
    streams: 0,
    pendingStarts: 0,
    pendingConsumers: 0,
    pendingAttemptOwners: 0,
    pendingAttempts: 0,
    latestAttemptToken: 10_000,
  });
});


test('a stale lease release cannot remove the same owner from a replacement entry after destruction',async()=>{
  const first=fakeStream('old');const second=fakeStream('fresh');let starts=0;
  const registry=new MediaSourceRegistry({getUserMedia:async()=>[first,second][starts++] as unknown as MediaStream});
  const stale=await registry.acquireCamera({ownerId:'manual',deviceId:'same'});registry.destroy();
  const fresh=await registry.acquireCamera({ownerId:'manual',deviceId:'same'});stale.release();
  assert.equal(registry.getLeasedStream('camera:same','manual'),fresh.stream);assert.equal(second.track.stopCount,0);
  fresh.release();assert.equal(second.track.stopCount,1);
});


test('late pre-destroy camera cleanup cannot decrement pending consumers of the new generation',async()=>{
  const oldStream=fakeStream('old-pending'),freshStream=fakeStream('fresh-pending');
  const resolvers:Array<(stream:MediaStream)=>void>=[];
  const registry=new MediaSourceRegistry({getUserMedia:()=>new Promise(resolve=>resolvers.push(resolve))});
  const stale=registry.acquireCamera({ownerId:'manual',deviceId:'same'});const rejected=assert.rejects(stale,/generation/);
  registry.destroy();const fresh=registry.acquireCamera({ownerId:'manual',deviceId:'same'});
  resolvers[0](oldStream as unknown as MediaStream);await rejected;
  assert.equal(registry.diagnostics().pendingConsumers,1);assert.equal(registry.diagnostics().pendingStarts,1);
  resolvers[1](freshStream as unknown as MediaStream);const lease=await fresh;assert.equal(lease.stream,freshStream);lease.release();
  assert.equal(registry.diagnostics().pendingConsumers,0);assert.equal(freshStream.track.stopCount,1);
});
