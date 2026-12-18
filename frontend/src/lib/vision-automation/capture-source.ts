import { OwnedImageResource } from "./image-resources.ts";
import {
  browserMediaSourceRegistry,
  type MediaSourceRegistry,
  type MediaStreamLease,
} from "./media-source-registry.ts";
import type {
  AutomationBinding,
  AutomationFrame,
  ImageResource,
  SourceDescriptor,
} from "./types.ts";

export interface CaptureCallbackToken {
  pageInstanceId?: string;
  pageGeneration: number;
  mode?: AutomationBinding["mode"];
  contextId?: string;
  automationTaskId: string;
  captureCycleId: string;
  cycleGeneration: number;
}

export interface FullCaptureCallbackToken extends AutomationBinding {
  captureCycleId: string;
  cycleGeneration: number;
}

export interface CaptureSource {
  readonly descriptor: SourceDescriptor;
  capture(signal: AbortSignal): Promise<AutomationFrame>;
  onEnded(listener: () => void): () => void;
  dispose(): void;
}

export interface CaptureFrameContext {
  stream: MediaStream;
  descriptor: SourceDescriptor;
  signal: AbortSignal;
}

export interface CreateLeasedCaptureSourceOptions {
  descriptor: SourceDescriptor;
  lease: MediaStreamLease;
  captureFrame: (context: CaptureFrameContext) => Promise<ImageResource>;
  onDispose?: () => void;
  now?: () => number;
}

export interface BrowserFrameCaptureOptions {
  /** Longest edge in pixels. Zero keeps the source resolution. */
  maxDimensionPx: number;
  thumbnailSizePx: number;
  jpegQuality: number;
}

export function raceWithAbort<T>(work: Promise<T>, signal: AbortSignal): Promise<T> {
  if (signal.aborted) return Promise.reject(signal.reason);
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => {
      cleanup();
      reject(signal.reason);
    };
    const cleanup = () => signal.removeEventListener("abort", onAbort);
    signal.addEventListener("abort", onAbort, { once: true });
    void work.then(
      (value) => {
        cleanup();
        resolve(value);
      },
      (error) => {
        cleanup();
        reject(error);
      },
    );
  });
}

export function createLeasedCaptureSource(
  options: CreateLeasedCaptureSourceOptions,
): CaptureSource {
  let disposed = false;
  let released = false;
  const endedListeners = new Set<() => void>();
  const onTrackEnded = () => endedListeners.forEach((listener) => listener());
  options.lease.stream.getTracks().forEach((track) => track.addEventListener("ended", onTrackEnded));
  return {
    descriptor: { ...options.descriptor },
    async capture(signal) {
      if (disposed) throw new Error("Capture source is disposed");
      if (signal.aborted) throw signal.reason;
      const pendingResource = Promise.resolve(options.captureFrame({
        stream: options.lease.stream,
        descriptor: options.descriptor,
        signal,
      }));
      void pendingResource.then((resource) => {
        if (signal.aborted || disposed) resource.dispose();
      }, () => undefined);
      const resource = await raceWithAbort(pendingResource, signal);
      if (signal.aborted || disposed) {
        resource.dispose();
        if (disposed && !signal.aborted) throw new Error("Capture source is disposed");
        throw signal.reason;
      }
      return {
        source: options.descriptor,
        resource,
        capturedAtMs: (options.now ?? Date.now)(),
      };
    },
    onEnded(listener) {
      endedListeners.add(listener);
      return () => endedListeners.delete(listener);
    },
    dispose() {
      if (disposed) return;
      disposed = true;
      options.lease.stream.getTracks().forEach((track) => track.removeEventListener("ended", onTrackEnded));
      endedListeners.clear();
      options.onDispose?.();
      if (!released) {
        released = true;
        options.lease.release();
      }
    },
  };
}

export async function acquireCameraCaptureSource(options: {
  ownerId: string;
  descriptor: SourceDescriptor;
  captureDimensionPx: number;
  frame: BrowserFrameCaptureOptions;
  signal?: AbortSignal;
  registry?: MediaSourceRegistry;
}): Promise<CaptureSource> {
  if (!options.descriptor.deviceId) throw new Error("Camera source requires deviceId");
  const lease = await (options.registry ?? browserMediaSourceRegistry).acquireCamera({
    ownerId: options.ownerId,
    deviceId: options.descriptor.deviceId,
    width: options.captureDimensionPx,
    height: options.captureDimensionPx,
    signal: options.signal,
  });
  const capturer = createBrowserFrameCapturer(options.frame);
  return createLeasedCaptureSource({
    descriptor: options.descriptor,
    lease,
    captureFrame: capturer.captureFrame,
    onDispose: capturer.dispose,
  });
}

export async function acquireDisplayCaptureSource(options: {
  ownerId: string;
  descriptor: SourceDescriptor;
  requestDisplay: () => Promise<MediaStream>;
  frame: BrowserFrameCaptureOptions;
  signal?: AbortSignal;
  registry?: MediaSourceRegistry;
}): Promise<CaptureSource> {
  const lease = await (options.registry ?? browserMediaSourceRegistry).acquireDisplay({
    ownerId: options.ownerId,
    requestDisplay: options.requestDisplay,
    signal: options.signal,
  });
  const capturer = createBrowserFrameCapturer(options.frame);
  return createLeasedCaptureSource({
    descriptor: options.descriptor,
    lease,
    captureFrame: capturer.captureFrame,
    onDispose: capturer.dispose,
  });
}

export function requestBrowserDisplayMedia(): Promise<MediaStream> {
  return navigator.mediaDevices.getDisplayMedia({ video: true, audio: false });
}

interface PersistentVideoState {
  video: HTMLVideoElement;
  stream: MediaStream | null;
  started: boolean;
}

function createBrowserFrameCapturer(options: BrowserFrameCaptureOptions): {
  captureFrame(context: CaptureFrameContext): Promise<ImageResource>;
  dispose(): void;
} {
  let state: PersistentVideoState | null = null;
  let disposed = false;
  return {
    captureFrame(context) {
      if (disposed) return Promise.reject(new Error("Capture source is disposed"));
      if (state === null) {
        const video = document.createElement("video");
        video.muted = true;
        video.playsInline = true;
        state = { video, stream: null, started: false };
      }
      return captureBrowserFrameWithVideo(context, options, state);
    },
    dispose() {
      if (disposed) return;
      disposed = true;
      if (state !== null) {
        state.video.pause();
        state.video.srcObject = null;
        state.stream = null;
        state.started = false;
        state = null;
      }
    },
  };
}

export async function captureBrowserFrame(
  context: CaptureFrameContext,
  options: BrowserFrameCaptureOptions,
): Promise<ImageResource> {
  if (context.signal.aborted) throw context.signal.reason;
  const video = document.createElement("video");
  video.muted = true;
  video.playsInline = true;
  const ephemeral: PersistentVideoState = { video, stream: null, started: false };
  try {
    return await captureBrowserFrameWithVideo(context, options, ephemeral);
  } finally {
    video.pause();
    video.srcObject = null;
  }
}

async function captureBrowserFrameWithVideo(
  context: CaptureFrameContext,
  options: BrowserFrameCaptureOptions,
  state: PersistentVideoState,
): Promise<ImageResource> {
  if (context.signal.aborted) throw context.signal.reason;
  const { video } = state;
  if (state.stream !== context.stream || video.srcObject !== context.stream) {
    video.srcObject = context.stream;
    state.stream = context.stream;
    state.started = false;
  }
  if (!state.started || video.paused || video.videoWidth === 0 || video.videoHeight === 0) {
    await raceWithAbort(Promise.resolve().then(() => video.play()), context.signal);
    state.started = true;
  }
  if (video.videoWidth === 0 || video.videoHeight === 0) {
    await waitForVideoFrame(video, context.stream, context.signal);
  }
  if (video.videoWidth === 0 || video.videoHeight === 0) {
    throw new Error("Captured video frame has zero dimensions");
  }
  const scale = options.maxDimensionPx === 0
    ? 1
    : Math.min(1, options.maxDimensionPx / Math.max(video.videoWidth, video.videoHeight));
  const width = Math.max(1, Math.floor(video.videoWidth * scale));
  const height = Math.max(1, Math.floor(video.videoHeight * scale));
  const rotation = context.descriptor.rotationDegrees ?? 0;
  const swapsAxes = rotation === 90 || rotation === 270;
  const canvas = document.createElement("canvas");
  canvas.width = swapsAxes ? height : width;
  canvas.height = swapsAxes ? width : height;
  const draw = canvas.getContext("2d");
  if (draw === null) throw new Error("Canvas 2D context is unavailable");
  if (scale < 1) draw.imageSmoothingQuality = "high";
  if (rotation !== 0) {
    draw.translate(canvas.width / 2, canvas.height / 2);
    draw.rotate(-rotation * Math.PI / 180);
    draw.translate(-width / 2, -height / 2);
  }
  draw.drawImage(video, 0, 0, width, height);
  const uploadBlob = await canvasToBlob(canvas, options.jpegQuality / 100, context.signal);

  const thumbnail = document.createElement("canvas");
  thumbnail.width = options.thumbnailSizePx;
  thumbnail.height = options.thumbnailSizePx;
  const thumbnailDraw = thumbnail.getContext("2d");
  if (thumbnailDraw === null) throw new Error("Thumbnail canvas context is unavailable");
  thumbnailDraw.drawImage(canvas, 0, 0, options.thumbnailSizePx, options.thumbnailSizePx);
  const thumbnailBlob = await canvasToBlob(thumbnail, 0.72, context.signal);
  return new OwnedImageResource(uploadBlob, thumbnailBlob, undefined, {
    quality: options.jpegQuality,
    longestEdgePx: Math.max(width, height),
  });
}

function streamVideoTracks(stream: MediaStream | null | undefined): MediaStreamTrack[] {
  if (!stream) return [];
  if (typeof stream.getVideoTracks === "function") return stream.getVideoTracks();
  if (typeof stream.getTracks === "function") return stream.getTracks();
  return [];
}

function waitForVideoFrame(
  video: HTMLVideoElement,
  stream: MediaStream,
  signal: AbortSignal,
): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(signal.reason);
      return;
    }
    const tracks = streamVideoTracks(stream);
    if (tracks.some((track) => track.readyState === "ended")) {
      reject(new Error("Capture video track ended before frame became ready"));
      return;
    }
    const cleanup = () => {
      video.removeEventListener?.("loadeddata", onLoaded);
      video.removeEventListener?.("error", onError);
      tracks.forEach((track) => track.removeEventListener?.("ended", onEnded));
      signal.removeEventListener("abort", onAbort);
    };
    const onLoaded = () => {
      cleanup();
      resolve();
    };
    const onError = () => {
      cleanup();
      reject(new Error("Video element failed while waiting for capture frame"));
    };
    const onEnded = () => {
      cleanup();
      reject(new Error("Capture video track ended before frame became ready"));
    };
    const onAbort = () => {
      cleanup();
      reject(signal.reason);
    };
    video.addEventListener?.("loadeddata", onLoaded, { once: true });
    video.addEventListener?.("error", onError, { once: true });
    tracks.forEach((track) => track.addEventListener?.("ended", onEnded, { once: true }));
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

function canvasToBlob(canvas: HTMLCanvasElement, quality: number, signal: AbortSignal): Promise<Blob> {
  if (signal.aborted) return Promise.reject(signal.reason);
  const encoding = new Promise<Blob>((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (blob === null) reject(new Error("Canvas JPEG encoding returned null"));
      else resolve(blob);
    }, "image/jpeg", quality);
  });
  return raceWithAbort(encoding, signal);
}
