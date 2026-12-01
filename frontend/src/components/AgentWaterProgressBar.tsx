'use client';

import React, { useEffect, useRef } from 'react';
import {
  getWebUIAvatarSize,
  getWebUIInferenceProgressBarAlpha,
  type WebUIConfig,
} from '@/lib/web-ui-config';
import {
  WATER_CYCLE_PERIOD_SECONDS,
  createWaterParticleSystem,
  sampleWaterSurface,
  stepWaterParticleSystem,
  type WaterParticleSystem,
  type WaterSurfacePoint,
  type WaterSurfaceSample,
} from '@/lib/water-wave-simulation';

export interface AgentWaterProgressBarProps {
  config?: WebUIConfig;
  heightPx?: number;
}

function traceSmoothWavePath(ctx: CanvasRenderingContext2D, points: readonly WaterSurfacePoint[]): void {
  if (points.length === 0) return;
  ctx.moveTo(points[0].x, points[0].y);
  if (points.length === 1) return;

  for (let i = 1; i < points.length - 1; i += 1) {
    const midX = (points[i].x + points[i + 1].x) * 0.5;
    const midY = (points[i].y + points[i + 1].y) * 0.5;
    ctx.quadraticCurveTo(points[i].x, points[i].y, midX, midY);
  }
  const last = points[points.length - 1];
  ctx.lineTo(last.x, last.y);
}

function buildClosedWaterVolumePath(
  ctx: CanvasRenderingContext2D,
  points: readonly WaterSurfacePoint[],
  width: number,
  height: number,
): void {
  if (points.length === 0) return;
  const cornerRadius = Math.min(10, height * 0.24, width * 0.08);

  ctx.beginPath();
  traceSmoothWavePath(ctx, points);
  ctx.lineTo(width, Math.max(0, height - cornerRadius));
  ctx.quadraticCurveTo(width, height, Math.max(0, width - cornerRadius), height);
  ctx.lineTo(Math.min(width, cornerRadius), height);
  ctx.quadraticCurveTo(0, height, 0, Math.max(0, height - cornerRadius));
  ctx.closePath();
}

function interpolateSurfaceY(points: readonly WaterSurfacePoint[], x: number): number {
  if (points.length === 0) return 0;
  if (x <= points[0].x) return points[0].y;
  const last = points[points.length - 1];
  if (x >= last.x) return last.y;

  let lo = 0;
  let hi = points.length - 1;
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1;
    if (points[mid].x <= x) lo = mid;
    else hi = mid;
  }

  const p0 = points[lo];
  const p1 = points[hi];
  const span = p1.x - p0.x;
  if (span <= 0.0001) return p0.y;
  const t = (x - p0.x) / span;
  return p0.y + (p1.y - p0.y) * t;
}

function drawBackWaveLayer(
  ctx: CanvasRenderingContext2D,
  width: number,
  height: number,
  back: readonly WaterSurfacePoint[],
): void {
  if (back.length < 2) return;

  const backGrad = ctx.createLinearGradient(0, 0, 0, height);
  backGrad.addColorStop(0, 'rgba(103, 232, 249, 0.36)');
  backGrad.addColorStop(0.55, 'rgba(14, 165, 233, 0.26)');
  backGrad.addColorStop(1, 'rgba(3, 105, 161, 0.18)');

  buildClosedWaterVolumePath(ctx, back, width, height);
  ctx.fillStyle = backGrad;
  ctx.fill();

  ctx.beginPath();
  traceSmoothWavePath(ctx, back);
  ctx.strokeStyle = 'rgba(224, 247, 255, 0.52)';
  ctx.lineWidth = 1.15;
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  ctx.stroke();
}

function drawMainWaterFill(
  ctx: CanvasRenderingContext2D,
  width: number,
  height: number,
  front: readonly WaterSurfacePoint[],
): void {
  if (front.length < 2) return;

  const oceanGrad = ctx.createLinearGradient(0, 0, 0, height);
  oceanGrad.addColorStop(0, 'rgba(125, 235, 255, 0.92)');
  oceanGrad.addColorStop(0.28, 'rgba(34, 211, 238, 0.90)');
  oceanGrad.addColorStop(0.64, 'rgba(14, 165, 233, 0.93)');
  oceanGrad.addColorStop(1, 'rgba(2, 102, 168, 0.96)');

  buildClosedWaterVolumePath(ctx, front, width, height);
  ctx.fillStyle = oceanGrad;
  ctx.fill();
}

function drawClippedVolumetricDetails(
  ctx: CanvasRenderingContext2D,
  width: number,
  height: number,
  surface: WaterSurfaceSample,
  particles: WaterParticleSystem,
): void {
  const { front, state } = surface;
  if (front.length < 2) return;

  ctx.save();
  buildClosedWaterVolumePath(ctx, front, width, height);
  ctx.clip();

  // Traveling sunlit radial glow
  const glowX = state.surgePosition * width;
  const glowY = height * 0.30;
  const glowRadius = Math.max(width * 0.26, height * 1.4);
  const sunGlow = ctx.createRadialGradient(glowX, glowY, 2, glowX, glowY, glowRadius);
  sunGlow.addColorStop(0, 'rgba(224, 252, 255, 0.42)');
  sunGlow.addColorStop(0.45, 'rgba(103, 232, 249, 0.16)');
  sunGlow.addColorStop(1, 'rgba(103, 232, 249, 0)');
  ctx.fillStyle = sunGlow;
  ctx.fillRect(0, 0, width, height);

  // Subtle under-crest depth shadow ribbon
  ctx.save();
  ctx.translate(0, 3.5);
  ctx.beginPath();
  traceSmoothWavePath(ctx, front);
  ctx.strokeStyle = 'rgba(3, 84, 138, 0.20)';
  ctx.lineWidth = 4.5;
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  ctx.stroke();
  ctx.restore();

  // 3 undulating subsurface caustic light ribbons
  ctx.save();
  ctx.globalCompositeOperation = 'screen';
  const ribbonSteps = 48;
  for (let k = 0; k < 3; k += 1) {
    const baseDepth = height * (0.22 + k * 0.17);
    const freq = 3.2 + k * 1.45;
    const speedScale = 0.9 + k * 0.24;
    const amp = height * (0.065 - k * 0.012);
    ctx.beginPath();
    for (let i = 0; i <= ribbonSteps; i += 1) {
      const u = i / ribbonSteps;
      const x = u * width;
      const surfY = interpolateSurfaceY(front, x);
      const y =
        surfY +
        baseDepth +
        Math.sin(u * Math.PI * freq - state.advectedPhase * speedScale + k * 1.35) * amp;
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.strokeStyle = `rgba(186, 247, 255, ${(0.24 - k * 0.045).toFixed(3)})`;
    ctx.lineWidth = 2.4 - k * 0.45;
    ctx.lineCap = 'round';
    ctx.stroke();
  }
  ctx.restore();

  // Soft luminous turquoise lower bounce highlight
  const bounceGrad = ctx.createLinearGradient(0, height * 0.60, 0, height);
  bounceGrad.addColorStop(0, 'rgba(45, 212, 191, 0)');
  bounceGrad.addColorStop(1, 'rgba(94, 234, 212, 0.28)');
  ctx.fillStyle = bounceGrad;
  ctx.fillRect(0, height * 0.58, width, height * 0.42);

  // Underwater micro-bubbles with white specular pinpoint
  for (const bubble of particles.bubbles) {
    const surfY = interpolateSurfaceY(front, bubble.x);
    const availableDepth = Math.max(4, height - surfY - bubble.radius);
    const y = surfY + bubble.depthRatio * availableDepth;
    if (y <= surfY + bubble.radius + 1 || y >= height - 1) continue;

    ctx.beginPath();
    ctx.arc(bubble.x, y, bubble.radius, 0, Math.PI * 2);
    ctx.fillStyle = 'rgba(224, 249, 255, 0.34)';
    ctx.fill();
    ctx.strokeStyle = 'rgba(255, 255, 255, 0.50)';
    ctx.lineWidth = 0.7;
    ctx.stroke();

    ctx.beginPath();
    ctx.arc(
      bubble.x - bubble.radius * 0.32,
      y - bubble.radius * 0.32,
      Math.max(0.45, bubble.radius * 0.28),
      0,
      Math.PI * 2,
    );
    ctx.fillStyle = 'rgba(255, 255, 255, 0.88)';
    ctx.fill();
  }

  ctx.restore();
}

function drawSurfaceMeniscusAndFoam(
  ctx: CanvasRenderingContext2D,
  front: readonly WaterSurfacePoint[],
): void {
  if (front.length < 2) return;

  ctx.beginPath();
  traceSmoothWavePath(ctx, front);
  ctx.strokeStyle = 'rgba(224, 250, 255, 0.86)';
  ctx.lineWidth = 1.6;
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  ctx.stroke();

  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  for (let i = 0; i < front.length - 1; i += 1) {
    const p0 = front[i];
    const p1 = front[i + 1];
    const foam = Math.max(p0.foamIntensity, p1.foamIntensity);
    if (foam <= 0.14) continue;

    const strength = Math.min(1, (foam - 0.14) / 0.86);

    // Sky-blue contrast halo
    ctx.beginPath();
    ctx.moveTo(p0.x, p0.y);
    ctx.lineTo(p1.x, p1.y);
    ctx.strokeStyle = `rgba(125, 211, 252, ${(0.52 * strength).toFixed(3)})`;
    ctx.lineWidth = 1.8 + 2.6 * strength;
    ctx.stroke();

    // Frothy ice-white band
    ctx.beginPath();
    ctx.moveTo(p0.x, p0.y - 0.3);
    ctx.lineTo(p1.x, p1.y - 0.3);
    ctx.strokeStyle = `rgba(240, 252, 255, ${(0.88 * strength).toFixed(3)})`;
    ctx.lineWidth = 1.1 + 1.5 * strength;
    ctx.stroke();

    // Crisp pure white crest tip highlight
    ctx.beginPath();
    ctx.moveTo(p0.x, p0.y - 0.6);
    ctx.lineTo(p1.x, p1.y - 0.6);
    ctx.strokeStyle = `rgba(255, 255, 255, ${(0.95 * strength).toFixed(3)})`;
    ctx.lineWidth = 0.75 + 0.65 * strength;
    ctx.stroke();
  }
}

function drawSplashPlumesAndDroplets(
  ctx: CanvasRenderingContext2D,
  surface: WaterSurfaceSample,
  particles: WaterParticleSystem,
): void {
  for (const plume of surface.rightSplashPlumes) {
    ctx.beginPath();
    ctx.moveTo(plume.startX, plume.startY);
    ctx.quadraticCurveTo(plume.ctrlX, plume.ctrlY, plume.endX, plume.endY);
    ctx.strokeStyle = `rgba(240, 252, 255, ${plume.alpha.toFixed(3)})`;
    ctx.lineWidth = Math.max(0.6, plume.width);
    ctx.lineCap = 'round';
    ctx.stroke();
  }

  for (const droplet of particles.droplets) {
    if (!droplet.active) continue;
    const progress = droplet.maxAge > 0 ? droplet.age / droplet.maxAge : 1;
    const fade = Math.max(0, 1 - progress * progress);
    if (fade <= 0.02) continue;

    ctx.beginPath();
    ctx.arc(droplet.x, droplet.y, droplet.radius, 0, Math.PI * 2);
    ctx.fillStyle = `rgba(224, 249, 255, ${(0.86 * fade).toFixed(3)})`;
    ctx.fill();

    ctx.beginPath();
    ctx.arc(droplet.x, droplet.y, Math.max(0.45, droplet.radius * 0.45), 0, Math.PI * 2);
    ctx.fillStyle = `rgba(255, 255, 255, ${(0.95 * fade).toFixed(3)})`;
    ctx.fill();
  }
}

export function drawWaterFrame(
  ctx: CanvasRenderingContext2D,
  width: number,
  height: number,
  surface: WaterSurfaceSample,
  particles: WaterParticleSystem,
): void {
  ctx.clearRect(0, 0, width, height);
  drawBackWaveLayer(ctx, width, height, surface.back);
  drawMainWaterFill(ctx, width, height, surface.front);
  drawClippedVolumetricDetails(ctx, width, height, surface, particles);
  drawSurfaceMeniscusAndFoam(ctx, surface.front);
  drawSplashPlumesAndDroplets(ctx, surface, particles);
}

export function AgentWaterProgressBar({ config, heightPx }: AgentWaterProgressBarProps) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const alpha = getWebUIInferenceProgressBarAlpha(config);
  const resolvedHeight = heightPx ?? Math.max(36, getWebUIAvatarSize(config));

  useEffect(() => {
    if (typeof window === 'undefined') return;
    const canvas = canvasRef.current;
    if (!canvas || typeof canvas.getContext !== 'function') return;

    const ctx = canvas.getContext('2d');
    if (
      !ctx ||
      typeof ctx.setTransform !== 'function' ||
      typeof ctx.clearRect !== 'function' ||
      typeof ctx.createLinearGradient !== 'function'
    ) {
      return;
    }

    let logicalWidth = Math.max(1, canvas.clientWidth || 320);
    let logicalHeight = Math.max(1, canvas.clientHeight || resolvedHeight);
    let particles = createWaterParticleSystem(logicalWidth, logicalHeight);
    let animationFrameId: number | null = null;
    let disposed = false;

    const syncCanvasSize = () => {
      const rect = typeof canvas.getBoundingClientRect === 'function'
        ? canvas.getBoundingClientRect()
        : null;
      const nextWidth = Math.max(1, Math.round(rect?.width || canvas.clientWidth || logicalWidth));
      const nextHeight = Math.max(1, Math.round(rect?.height || canvas.clientHeight || resolvedHeight));
      const dpr = Math.min(2, Math.max(1, window.devicePixelRatio || 1));
      const pixelWidth = Math.max(1, Math.round(nextWidth * dpr));
      const pixelHeight = Math.max(1, Math.round(nextHeight * dpr));

      if (canvas.width !== pixelWidth) canvas.width = pixelWidth;
      if (canvas.height !== pixelHeight) canvas.height = pixelHeight;

      if (Math.abs(nextWidth - logicalWidth) > 24) {
        particles = createWaterParticleSystem(nextWidth, nextHeight);
      }
      logicalWidth = nextWidth;
      logicalHeight = nextHeight;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    };

    syncCanvasSize();

    const prefersReducedMotion =
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    const renderAtTime = (timeSeconds: number, dtSeconds: number) => {
      const surface = sampleWaterSurface(logicalWidth, logicalHeight, timeSeconds);
      if (dtSeconds > 0) {
        stepWaterParticleSystem(particles, logicalWidth, logicalHeight, surface, dtSeconds);
      }
      drawWaterFrame(ctx, logicalWidth, logicalHeight, surface, particles);
    };

    let resizeObserver: ResizeObserver | null = null;
    const handleResize = () => {
      syncCanvasSize();
      if (prefersReducedMotion) {
        renderAtTime(WATER_CYCLE_PERIOD_SECONDS * 0.46, 0);
      }
    };

    if (typeof ResizeObserver === 'function') {
      resizeObserver = new ResizeObserver(handleResize);
      resizeObserver.observe(canvas);
    } else {
      window.addEventListener('resize', handleResize);
    }

    if (prefersReducedMotion || typeof window.requestAnimationFrame !== 'function') {
      renderAtTime(WATER_CYCLE_PERIOD_SECONDS * 0.46, 0);
      return () => {
        disposed = true;
        if (resizeObserver) resizeObserver.disconnect();
        else window.removeEventListener('resize', handleResize);
      };
    }

    let startMs: number | null = null;
    let prevMs: number | null = null;

    const tick = (nowMs: number) => {
      if (disposed) return;
      if (startMs === null) startMs = nowMs;
      const dtSeconds = prevMs === null ? 0 : (nowMs - prevMs) / 1000;
      prevMs = nowMs;
      const elapsedSeconds = (nowMs - startMs) / 1000;
      renderAtTime(elapsedSeconds, dtSeconds);
      if (typeof window.requestAnimationFrame === 'function') {
        animationFrameId = window.requestAnimationFrame(tick);
      }
    };

    animationFrameId = window.requestAnimationFrame(tick);

    return () => {
      disposed = true;
      if (animationFrameId !== null && typeof window.cancelAnimationFrame === 'function') {
        window.cancelAnimationFrame(animationFrameId);
      }
      if (resizeObserver) resizeObserver.disconnect();
      else window.removeEventListener('resize', handleResize);
    };
  }, [resolvedHeight]);

  return (
    <div
      role="progressbar"
      aria-label="推理进行中"
      aria-busy="true"
      data-testid="agent-water-progress-bar"
      className="relative w-full overflow-visible bg-transparent border-0 shadow-none pointer-events-none select-none"
      style={{ height: resolvedHeight, opacity: alpha }}
    >
      <canvas
        ref={canvasRef}
        aria-hidden="true"
        className="block h-full w-full bg-transparent"
      />
    </div>
  );
}

export default AgentWaterProgressBar;
