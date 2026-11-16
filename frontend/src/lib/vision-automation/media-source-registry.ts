import {getAccessSnapshot, subscribeAccess} from "../access-security.ts";
export interface CameraDeviceDescriptor {
  deviceId: string;
  label: string;
}

export interface MediaStreamLease {
  ownerId: string;
  sourceKey: string;
  stream: MediaStream;
  release(): void;
}

export interface AcquireCameraOptions {
  ownerId: string;
  deviceId: string;
  width?: number;
  height?: number;
  signal?: AbortSignal;
}

export interface AcquireDisplayOptions {
  ownerId: string;
  requestDisplay: () => Promise<MediaStream>;
  signal?: AbortSignal;
}

export interface MediaSourceRegistryDependencies {
  getUserMedia?: (constraints: MediaStreamConstraints) => Promise<MediaStream>;
  enumerateDevices?: () => Promise<MediaDeviceInfo[]>;
}

export interface MediaSourceRegistryDiagnostics {
  streams: number;
  pendingStarts: number;
  pendingConsumers: number;
  pendingAttemptOwners: number;
  pendingAttempts: number;
  latestAttemptToken: number;
}

interface StreamEntry {
  stream: MediaStream;
  owners: Map<string, symbol>;
  stopped: boolean;
  cameraSetup?: Promise<void>;
  cancelCameraSetup?: () => void;
}

interface AcquisitionAttempt {
  token: number;
  ownerId: string;
  kind: "camera" | "display";
  valid: boolean;
}

function abortReason(signal: AbortSignal): Error {
  return signal.reason instanceof Error
    ? signal.reason
    : new DOMException("Media acquisition aborted", "AbortError");
}

const CAMERA_MODE_CONTROLS = ["focusMode", "exposureMode", "whiteBalanceMode"] as const;
const AUTOMATIC_CAMERA_MODES = ["continuous", "single-shot"] as const;
const CAMERA_READBACK_MODES: readonly string[] = ["none", "manual", ...AUTOMATIC_CAMERA_MODES];
type CameraModeControl = typeof CAMERA_MODE_CONTROLS[number];
type CameraModeCapabilities = MediaTrackCapabilities & Partial<Record<CameraModeControl, string[]>>;
type CameraModeConstraints = MediaTrackConstraintSet & Partial<Record<CameraModeControl, typeof AUTOMATIC_CAMERA_MODES[number]>>;
type CameraModeSettings = MediaTrackSettings & Partial<Record<CameraModeControl, string>>;

function reportsDifferentCameraMode(track: MediaStreamTrack, control: CameraModeControl, requestedMode: string): boolean {
  try {
    const settings = track.getSettings?.() as CameraModeSettings | undefined;
    const actual = settings?.[control];
    return actual !== undefined && actual !== requestedMode && CAMERA_READBACK_MODES.includes(actual);
  } catch {
    return false;
  }
}

function isChromiumMixedConstraintsError(error: unknown): boolean {
  return typeof error === "object" && error !== null
    && "name" in error && error.name === "OverconstrainedError"
    && "message" in error && typeof error.message === "string"
    && error.message.includes("Mixing ImageCapture and non-ImageCapture");
}

async function applyAutomaticCameraModes(stream: MediaStream, isCurrent: () => boolean): Promise<void> {
  const track = stream.getVideoTracks?.()[0];
  if (!track?.getCapabilities || !track.applyConstraints || !isCurrent()) return;

  const capabilities = track.getCapabilities() as CameraModeCapabilities;
  const canConfigure = () => isCurrent() && track.readyState !== "ended";
  let base = track.getConstraints?.() ?? {};
  let applied: CameraModeConstraints = {};
  for (const control of CAMERA_MODE_CONTROLS) {
    for (const mode of AUTOMATIC_CAMERA_MODES) {
      if (!canConfigure()) return;
      if (!capabilities[control]?.includes(mode)) continue;

      const next = { ...applied, [control]: mode };
      try {
        try {
          await track.applyConstraints({ ...base, advanced: [next, ...(base.advanced ?? [])] });
        } catch (error) {
          // Some Chromium versions use a separate path for image controls.
          // Sending only those controls leaves the negotiated capture mode intact.
          if (!isChromiumMixedConstraintsError(error)) throw error;
          if (!canConfigure()) return;
          base = {};
          await track.applyConstraints({ advanced: [next] });
        }
        if (!canConfigure()) return;
        if (reportsDifferentCameraMode(track, control, mode)) continue;
        applied = next;
        break;
      } catch {
        // An advertised mode can still fail. Keep configuring the other controls.
      }
    }
  }
}

export class MediaSourceRegistry {
  private readonly streams = new Map<string, StreamEntry>();
  private readonly pendingStarts = new Map<string, Promise<MediaStream>>();
  private readonly pendingConsumers = new Map<string, number>();
  private readonly pendingAttemptsByOwner = new Map<string, Set<AcquisitionAttempt>>();
  private readonly stoppedStreams = new WeakSet<MediaStream>();
  private cachedDevices: CameraDeviceDescriptor[] | null = null;
  private enumerationPromise: Promise<CameraDeviceDescriptor[]> | null = null;
  private permissionGranted = false;
  private lifecycleGeneration = 0;
  private deviceEnumerationGeneration = 0;
  private attemptSequence = 0;
  private readonly getUserMediaDependency?: (constraints: MediaStreamConstraints) => Promise<MediaStream>;
  private readonly enumerateDevicesDependency?: () => Promise<MediaDeviceInfo[]>;

  constructor(dependencies: MediaSourceRegistryDependencies = {}) {
    this.getUserMediaDependency = dependencies.getUserMedia;
    this.enumerateDevicesDependency = dependencies.enumerateDevices;
  }

  acquireCamera(options: AcquireCameraOptions): Promise<MediaStreamLease> {
    const sourceKey = `camera:${options.deviceId}`;
    const {width = 0, height = 0} = options;
    const deviceId = {exact: options.deviceId};
    const constraints: MediaStreamConstraints = {
      video: {
        deviceId,
        ...(width > 0 ? { width: { ideal: width, max: width } } : {}),
        ...(height > 0 ? { height: { ideal: height, max: height } } : {}),
      },
      audio: false,
    };
    return this.acquire(
      sourceKey,
      options.ownerId,
      async () => {
        const lifecycleGeneration = this.lifecycleGeneration;
        try {
          return await this.getUserMedia(constraints);
        } catch (error) {
          if (lifecycleGeneration !== this.lifecycleGeneration || (width <= 0 && height <= 0)
            || !(error instanceof DOMException) || error.name !== 'OverconstrainedError') throw error;
          return this.getUserMedia({video: {deviceId}, audio: false});
        }
      },
      options.signal,
    );
  }

  acquireDisplay(options: AcquireDisplayOptions): Promise<MediaStreamLease> {
    if (!options.ownerId.trim()) return Promise.reject(new Error("Media stream ownerId is required"));
    if (options.signal?.aborted) return Promise.reject(abortReason(options.signal));

    const sourceKey = `display:${options.ownerId}`;
    this.invalidateOwnerAttempts(options.ownerId, "display");
    const attempt = this.createAttempt(options.ownerId, "display");
    const lifecycleGeneration = this.lifecycleGeneration;
    this.releaseSource(sourceKey, options.ownerId);

    let request: Promise<MediaStream>;
    try {
      // Keep this invocation before any await so Retry retains its user gesture.
      request = Promise.resolve(options.requestDisplay());
    } catch (error) {
      request = Promise.reject(error);
    }

    const onAbort = () => {
      this.invalidateAttempt(attempt);
      this.releaseSource(sourceKey, options.ownerId);
    };
    options.signal?.addEventListener("abort", onAbort, { once: true });

    return request.then((stream) => {
      if (
        options.signal?.aborted
        || lifecycleGeneration !== this.lifecycleGeneration
        || !attempt.valid
      ) {
        this.stopStream(stream);
        if (options.signal?.aborted) throw abortReason(options.signal);
        throw new DOMException("Display acquisition generation changed", "AbortError");
      }

      const previous = this.streams.get(sourceKey);
      if (previous !== undefined) this.stopEntry(sourceKey, previous);
      const entry: StreamEntry = { stream, owners: new Map(), stopped: false };
      this.streams.set(sourceKey, entry);
      this.permissionGranted = true;
      return this.createLease(sourceKey, options.ownerId, entry, "display");
    }).finally(() => {
      options.signal?.removeEventListener("abort", onAbort);
      this.invalidateAttempt(attempt);
    });
  }

  async enumerateCameraDevices(warmPermission = true): Promise<CameraDeviceDescriptor[]> {
    if (this.cachedDevices !== null) return [...this.cachedDevices];
    if (this.enumerationPromise !== null) return this.enumerationPromise;
    const lifecycleGeneration = this.lifecycleGeneration;
    const enumerationGeneration = this.deviceEnumerationGeneration;
    const stillCurrent = () => lifecycleGeneration === this.lifecycleGeneration
      && enumerationGeneration === this.deviceEnumerationGeneration;
    const request = (async () => {
      let devices: MediaDeviceInfo[] | undefined;
      if (warmPermission && !this.permissionGranted) {
        try {
          const stream = await this.getUserMedia({
            video: { width: { ideal: 320 }, height: { ideal: 240 } },
            audio: false,
          });
          this.stopStream(stream);
          if (!stillCurrent()) return [];
          this.permissionGranted = true;
        } catch (error) {
          if (!stillCurrent()) return [];
          if (!(error instanceof DOMException) || !['NotSupportedError', 'NotReadableError', 'OverconstrainedError', 'AbortError'].includes(error.name)) throw error;
          // A failing default camera does not prevent selection of a device
          // the browser has already made available to this page.
          devices = await this.enumerateDevices();
          if (!devices.some(device => device.kind === 'videoinput' && device.deviceId)) throw error;
        }
      }
      devices ??= await this.enumerateDevices();
      if (!stillCurrent()) return [];
      const cameras = devices
        .filter((device) => device.kind === "videoinput" && device.deviceId)
        .map((device, index) => ({
          deviceId: device.deviceId,
          label: device.label || `摄像头 ${index + 1}`,
        }));
      this.cachedDevices = cameras;
      return [...cameras];
    })();
    this.enumerationPromise = request;
    const clearEnumeration = () => {
      if (this.enumerationPromise === request) this.enumerationPromise = null;
    };
    void request.then(clearEnumeration, clearEnumeration);
    return request;
  }

  clearDeviceCache(): void {
    this.deviceEnumerationGeneration += 1;
    this.cachedDevices = null;
    this.permissionGranted = false;
    this.enumerationPromise = null;
  }

  getLeasedStream(sourceKey: string, ownerId: string): MediaStream | null {
    const entry = this.streams.get(sourceKey);
    return entry?.owners.has(ownerId) && entry.stream.active && !entry.cancelCameraSetup ? entry.stream : null;
  }

  ownerLeaseCount(ownerId: string): number {
    let count = 0;
    this.streams.forEach((entry) => {
      if (entry.owners.has(ownerId)) count += 1;
    });
    return count;
  }

  diagnostics(): MediaSourceRegistryDiagnostics {
    let pendingAttempts = 0;
    this.pendingAttemptsByOwner.forEach((attempts) => {
      pendingAttempts += attempts.size;
    });
    return {
      streams: this.streams.size,
      pendingStarts: this.pendingStarts.size,
      pendingConsumers: this.pendingConsumers.size,
      pendingAttemptOwners: this.pendingAttemptsByOwner.size,
      pendingAttempts,
      latestAttemptToken: this.attemptSequence,
    };
  }

  releaseSource(sourceKey: string, ownerId: string): void {
    const entry = this.streams.get(sourceKey);
    if (entry === undefined || !entry.owners.delete(ownerId)) return;
    if (entry.owners.size === 0) this.stopEntry(sourceKey, entry);
  }

  releaseOwner(ownerId: string): void {
    this.invalidateOwnerAttempts(ownerId);
    for (const [sourceKey, entry] of Array.from(this.streams.entries())) {
      if (!entry.owners.delete(ownerId)) continue;
      if (entry.owners.size === 0) this.stopEntry(sourceKey, entry);
    }
  }

  destroy(): void {
    this.lifecycleGeneration += 1;
    this.streams.forEach((entry, sourceKey) => this.stopEntry(sourceKey, entry));
    this.streams.clear();
    this.pendingStarts.clear();
    this.pendingConsumers.clear();
    this.pendingAttemptsByOwner.forEach((attempts) => {
      attempts.forEach((attempt) => { attempt.valid = false; });
    });
    this.pendingAttemptsByOwner.clear();
    this.clearDeviceCache();
  }

  private async acquire(
    sourceKey: string,
    ownerId: string,
    start: () => Promise<MediaStream>,
    signal?: AbortSignal,
  ): Promise<MediaStreamLease> {
    if (!ownerId.trim()) throw new Error("Media stream ownerId is required");
    if (signal?.aborted) throw abortReason(signal);
    const attempt = this.createAttempt(ownerId, "camera");
    const lifecycleGeneration = this.lifecycleGeneration;
    let lease: MediaStreamLease | undefined;
    const onAbort = () => {
      this.invalidateAttempt(attempt);
      lease?.release();
    };
    signal?.addEventListener("abort", onAbort, { once: true });
    try {
      let entry = this.streams.get(sourceKey);
      if (entry === undefined || !entry.stream.active) {
        if (entry !== undefined) this.stopEntry(sourceKey, entry);
        let pending = this.pendingStarts.get(sourceKey);
        if (pending === undefined) {
          // Invoke camera acquisition before the first await so concurrent owners share one start.
          pending = Promise.resolve(start());
          this.pendingStarts.set(sourceKey, pending);
          const clearPending = () => {
            if (this.pendingStarts.get(sourceKey) === pending) this.pendingStarts.delete(sourceKey);
          };
          void pending.then(clearPending, clearPending);
        }
        this.pendingConsumers.set(sourceKey, (this.pendingConsumers.get(sourceKey) ?? 0) + 1);
        try {
          const stream = await pending;
          if (lifecycleGeneration !== this.lifecycleGeneration) {
            this.stopStream(stream);
            throw new DOMException("Media registry generation changed", "AbortError");
          }
          entry = this.streams.get(sourceKey);
          if (entry === undefined) {
            entry = { stream, owners: new Map(), stopped: false };
            this.streams.set(sourceKey, entry);
          } else if (entry.stream !== stream) {
            this.stopStream(stream);
          }
          if (signal?.aborted || !attempt.valid) {
            if (entry.owners.size === 0 && this.pendingConsumers.get(sourceKey) === 1) {
              this.stopEntry(sourceKey, entry);
            }
            if (signal?.aborted) throw abortReason(signal);
            throw new DOMException("Media owner attempt invalidated", "AbortError");
          }
        } finally {
          if (lifecycleGeneration === this.lifecycleGeneration) {
            const remaining = (this.pendingConsumers.get(sourceKey) ?? 1) - 1;
            if (remaining === 0) this.pendingConsumers.delete(sourceKey);
            else this.pendingConsumers.set(sourceKey, remaining);
          }
        }
      }
      if (signal?.aborted || !attempt.valid) {
        if (entry.owners.size === 0) this.stopEntry(sourceKey, entry);
        if (signal?.aborted) throw abortReason(signal);
        throw new DOMException("Media owner attempt invalidated", "AbortError");
      }
      lease = this.createLease(sourceKey, ownerId, entry);
      await (entry.cameraSetup ??= this.setupCamera(entry));
      if (lifecycleGeneration !== this.lifecycleGeneration) {
        throw new DOMException("Media registry generation changed", "AbortError");
      }
      if (signal?.aborted) throw abortReason(signal);
      if (!attempt.valid || entry.stopped) {
        throw new DOMException("Media owner attempt invalidated", "AbortError");
      }
      if (!entry.stream.active) {
        lease.release();
        throw new DOMException("Camera stream ended during setup", "NotReadableError");
      }
      this.permissionGranted = true;
      return lease;
    } finally {
      signal?.removeEventListener("abort", onAbort);
      this.unregisterAttempt(attempt);
    }
  }

  private setupCamera(entry: StreamEntry): Promise<void> {
    return new Promise<void>((resolve) => {
      entry.cancelCameraSetup = resolve;
      // Unsupported controls or missing browser APIs must never prevent capture.
      void applyAutomaticCameraModes(entry.stream, () => !entry.stopped && entry.stream.active)
        .then(resolve, resolve);
    }).finally(() => { entry.cancelCameraSetup = undefined; });
  }

  private createAttempt(ownerId: string, kind: AcquisitionAttempt["kind"]): AcquisitionAttempt {
    this.attemptSequence += 1;
    const attempt: AcquisitionAttempt = {
      token: this.attemptSequence,
      ownerId,
      kind,
      valid: true,
    };
    const ownerAttempts = this.pendingAttemptsByOwner.get(ownerId) ?? new Set<AcquisitionAttempt>();
    ownerAttempts.add(attempt);
    this.pendingAttemptsByOwner.set(ownerId, ownerAttempts);
    return attempt;
  }

  private invalidateAttempt(attempt: AcquisitionAttempt): void {
    attempt.valid = false;
    this.unregisterAttempt(attempt);
  }

  private unregisterAttempt(attempt: AcquisitionAttempt): void {
    const ownerAttempts = this.pendingAttemptsByOwner.get(attempt.ownerId);
    if (ownerAttempts === undefined) return;
    ownerAttempts.delete(attempt);
    if (ownerAttempts.size === 0) this.pendingAttemptsByOwner.delete(attempt.ownerId);
  }

  private invalidateOwnerAttempts(ownerId: string, kind?: AcquisitionAttempt["kind"]): void {
    const ownerAttempts = this.pendingAttemptsByOwner.get(ownerId);
    if (ownerAttempts === undefined) return;
    for (const attempt of Array.from(ownerAttempts)) {
      if (kind !== undefined && attempt.kind !== kind) continue;
      attempt.valid = false;
      ownerAttempts.delete(attempt);
    }
    if (ownerAttempts.size === 0) this.pendingAttemptsByOwner.delete(ownerId);
  }

  private createLease(
    sourceKey: string,
    ownerId: string,
    entry: StreamEntry,
    publicSourceKey = sourceKey,
  ): MediaStreamLease {
    const registration = Symbol(ownerId);
    entry.owners.set(ownerId, registration);
    return {
      ownerId,
      sourceKey: publicSourceKey,
      stream: entry.stream,
      release: () => {
        if (this.streams.get(sourceKey) === entry && entry.owners.get(ownerId) === registration) {
          this.releaseSource(sourceKey, ownerId);
        }
      },
    };
  }

  private stopEntry(sourceKey: string, entry: StreamEntry): void {
    if (entry.stopped) return;
    entry.stopped = true;
    entry.cancelCameraSetup?.();
    this.stopStream(entry.stream);
    if (this.streams.get(sourceKey) === entry) this.streams.delete(sourceKey);
  }

  private stopStream(stream: MediaStream): void {
    if (this.stoppedStreams.has(stream)) return;
    this.stoppedStreams.add(stream);
    stream.getTracks().forEach((track) => track.stop());
  }

  private getUserMedia(constraints: MediaStreamConstraints): Promise<MediaStream> {
    if (this.getUserMediaDependency !== undefined) return this.getUserMediaDependency(constraints);
    return navigator.mediaDevices.getUserMedia(constraints);
  }

  private enumerateDevices(): Promise<MediaDeviceInfo[]> {
    if (this.enumerateDevicesDependency !== undefined) return this.enumerateDevicesDependency();
    return navigator.mediaDevices.enumerateDevices();
  }
}

export const browserMediaSourceRegistry = new MediaSourceRegistry();
// Invalidate pending permission callbacks too; a late stream must be stopped.
subscribeAccess(() => {
  if (!getAccessSnapshot().status?.authenticated) browserMediaSourceRegistry.destroy();
});

if (typeof window !== "undefined") {
  window.addEventListener("beforeunload", () => browserMediaSourceRegistry.destroy());
}
