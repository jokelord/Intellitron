export type VisionAutomationPhase =
  | "idle"
  | "starting"
  | "capturing"
  | "freezing"
  | "waiting_for_model"
  | "capturing_during_model"
  | "waiting_for_sources"
  | "paused_source_error"
  | "retryable_submit_error"
  | "aborting";

export interface AutomationBinding {
  pageInstanceId: string;
  pageGeneration: number;
  mode: "chat" | "agent";
  contextId: string;
  automationTaskId: string;
}

export const FRAME_ROTATIONS_DEGREES = [0, 90, 180, 270] as const;
export type FrameRotationDegrees = typeof FRAME_ROTATIONS_DEGREES[number];

export interface SourceDescriptor {
  sourceId: string;
  kind: "display" | "camera";
  stableAlias: "desktop" | `camera_${number}`;
  label: string;
  deviceId?: string;
  /** Counterclockwise rotation applied before encoding this source's frames. */
  rotationDegrees?: FrameRotationDegrees;
}

export interface ImageResource {
  uploadBlob: Blob | null;
  readonly uploadJpeg?: Readonly<{ quality: number; longestEdgePx: number }>;
  thumbnailBlob: Blob | null;
  disposed: boolean;
  acquireObjectURL(kind: "upload" | "thumbnail"): string;
  releaseObjectURL(url: string): boolean;
  dispose(): void;
}

export interface AutomationFrame {
  source: SourceDescriptor;
  resource: ImageResource;
  capturedAtMs?: number;
}

export interface TickBundle {
  tickIndex: number;
  timestampMs: number;
  relativeTimeSeconds: number;
  frames: readonly AutomationFrame[];
}

export interface CompressionTier {
  quality: number;
  maxDimensionPx: number;
}
