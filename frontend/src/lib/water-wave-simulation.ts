export const WATER_CYCLE_PERIOD_SECONDS = 6.2;
export const DEFAULT_WATER_SAMPLE_COUNT = 144;

export interface WaterFlowState {
  theta: number;
  surgePosition: number;
  flowVelocity: number;
  advectedPhase: number;
  ripplePhase: number;
  tiltFactor: number;
  rightWallImpact: number;
  leftWallRebound: number;
  crestLean: number;
}

export interface WaterSurfacePoint {
  x: number;
  y: number;
  foamIntensity: number;
}

export interface WaterSplashPlume {
  startX: number;
  startY: number;
  ctrlX: number;
  ctrlY: number;
  endX: number;
  endY: number;
  alpha: number;
  width: number;
}

export interface WaterSurfaceSample {
  width: number;
  height: number;
  state: WaterFlowState;
  front: WaterSurfacePoint[];
  back: WaterSurfacePoint[];
  rightSplashPlumes: WaterSplashPlume[];
}

export interface WaterBubbleParticle {
  baseX: number;
  travelSpan: number;
  x: number;
  radius: number;
  baseDepthRatio: number;
  depthRatio: number;
  phase: number;
  wobbleHarmonic: number;
}

export interface WaterDropletParticle {
  active: boolean;
  x: number;
  y: number;
  vx: number;
  vy: number;
  radius: number;
  age: number;
  maxAge: number;
}

export interface WaterParticleSystem {
  bubbles: WaterBubbleParticle[];
  droplets: WaterDropletParticle[];
  emitAccumulator: number;
  nextSeed: number;
}

const TAU = Math.PI * 2;
const BUBBLE_COUNT = 12;
const DROPLET_POOL_SIZE = 18;

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value));
}

function nextUnitRandom(system: WaterParticleSystem): number {
  system.nextSeed = (Math.imul(system.nextSeed, 1664525) + 1013904223) >>> 0;
  return system.nextSeed / 0x1_0000_0000;
}

/**
 * Computes C-infinity periodic flow parameters over WATER_CYCLE_PERIOD_SECONDS.
 * Every derived signal depends on theta only through integer-harmonic trig
 * functions (cos/sin of k * theta), guaranteeing exact continuity across round
 * boundaries (n * T) and turnaround points (T / 2).
 */
export function computeWaterFlowState(timeSeconds: number): WaterFlowState {
  const omega = TAU / WATER_CYCLE_PERIOD_SECONDS;
  const safeTime = Number.isFinite(timeSeconds) ? timeSeconds : 0;
  const theta = ((safeTime * omega) % TAU + TAU) % TAU;
  const surgePosition = 0.5 * (1 - Math.cos(theta));
  const flowVelocity = Math.sin(theta);
  const advectedPhase = 10.5 * surgePosition;
  const ripplePhase = 2 * theta;
  const tiltFactor = Math.cos(theta - 0.38);
  const rightWallImpact = Math.exp(5.2 * (Math.cos(theta - (Math.PI + 0.14)) - 1));
  const leftWallRebound = 0.32 * Math.exp(5.6 * (Math.cos(theta - 0.14) - 1));
  const crestLean = flowVelocity;

  return {
    theta,
    surgePosition,
    flowVelocity,
    advectedPhase,
    ripplePhase,
    tiltFactor,
    rightWallImpact,
    leftWallRebound,
    crestLean,
  };
}

export function sampleWaterSurface(
  width: number,
  height: number,
  timeSeconds: number,
  sampleCount: number = DEFAULT_WATER_SAMPLE_COUNT,
): WaterSurfaceSample {
  const W = Math.max(1, width);
  const H = Math.max(1, height);
  const N = Math.max(24, Math.floor(sampleCount));
  const state = computeWaterFlowState(timeSeconds);

  const leanAngle = 0.65 * state.crestLean;

  const front: WaterSurfacePoint[] = [];
  const back: WaterSurfacePoint[] = [];

  for (let i = 0; i <= N; i += 1) {
    const u = i / N;
    const s = 2 * u - 1;
    const dRight = 1 - u;

    const baseDepth = H * 0.50;
    const tiltOffset = -state.tiltFactor * s * (H * 0.115);
    const surgeDist = u - state.surgePosition;
    const surgeEnv = 0.72 + 0.48 * Math.exp(-(surgeDist * surgeDist) / (2 * 0.28 * 0.28));

    // Only 2*pi-periodic functions and integer multiples of theta appear here,
    // keeping every wave harmonic C-infinity across every cycle wrap.
    const a1 = u * TAU * 2.35 - state.advectedPhase * 1.05 + 0.18 * Math.sin(state.ripplePhase);
    const a2 = u * TAU * 4.20 - state.advectedPhase * 1.55 - state.theta;
    const a3 = u * TAU * 9.50 - state.advectedPhase * 2.10 + 3 * state.theta;

    const w1 =
      (Math.sin(a1) + 0.30 * Math.sin(2 * a1 - leanAngle) + 0.08 * Math.sin(3 * a1 - 1.4 * leanAngle)) *
      (H * 0.145) *
      surgeEnv;
    const w2 = (Math.sin(a2) + 0.24 * Math.sin(2 * a2 - leanAngle)) * (H * 0.068) * surgeEnv;
    const w3 = Math.sin(a3) * (H * 0.022);

    const wallPin = Math.sin(u * Math.PI);
    const gerstnerPinch = (Math.cos(a1) * 0.0085 + Math.cos(a2) * 0.0035) * W * wallPin;
    const flowLeanShift =
      (Math.sin(a1) * 0.0065 + Math.sin(a2) * 0.0025) * W * state.crestLean * wallPin;
    const xShift = gerstnerPinch + flowLeanShift;
    const x = i === 0 ? 0 : i === N ? W : clamp(u * W + xShift, 0, W);

    const wallRunUp = state.rightWallImpact * (H * 0.34) * Math.exp(-Math.pow(dRight / 0.068, 1.55));
    const wallScoop = -state.rightWallImpact * (H * 0.055) * Math.exp(-Math.pow((dRight - 0.13) / 0.07, 2));
    const leftLift = state.leftWallRebound * (H * 0.20) * Math.exp(-Math.pow(u / 0.06, 1.6));

    const crestHeight = w1 + w2 + w3;
    const frontDepth = clamp(
      baseDepth + tiltOffset + crestHeight + wallRunUp + wallScoop + leftLift,
      H * 0.16,
      H * 0.92,
    );
    const frontY = H - frontDepth;

    const crestNorm = Math.max(0, (w1 + w2) / (H * 0.20) - 0.30);
    const wallFoam = Math.max(0, (wallRunUp / (H * 0.24)) * 0.95);
    const foamIntensity = Math.min(1, crestNorm * 1.35 + wallFoam);

    front.push({ x, y: frontY, foamIntensity });

    const b1 = a1 + 1.55;
    const b2 = a2 - 1.15;
    const backCrest =
      Math.sin(b1) * (H * 0.105) * surgeEnv + Math.sin(b2) * (H * 0.048) * surgeEnv;
    const backDepth = clamp(
      baseDepth + H * 0.05 + tiltOffset * 0.78 + backCrest + 0.62 * wallRunUp + 0.55 * leftLift,
      H * 0.20,
      H * 0.88,
    );
    const backX = i === 0 ? 0 : i === N ? W : clamp(u * W, 0, W);
    back.push({ x: backX, y: H - backDepth, foamIntensity: 0 });
  }

  const rightSplashPlumes: WaterSplashPlume[] = [];
  const rawPlume = clamp((state.rightWallImpact - 0.10) / 0.90, 0, 1);
  const plumeEase = rawPlume * rawPlume * (3 - 2 * rawPlume);
  if (plumeEase > 0) {
    const impact = state.rightWallImpact;
    const tipEnd = front[N];
    const tipInner = front[Math.max(0, N - 2)];
    rightSplashPlumes.push(
      {
        startX: Math.max(0, tipEnd.x - 1),
        startY: tipEnd.y,
        ctrlX: Math.max(0, W - 4.5 * plumeEase),
        ctrlY: Math.max(1, tipEnd.y - 10.5 * impact * plumeEase),
        endX: Math.max(0, W - 11 * plumeEase),
        endY: Math.max(2, tipEnd.y - 13.5 * impact * plumeEase),
        alpha: Math.min(0.95, impact * 0.92 * plumeEase),
        width: 2.05 * impact * plumeEase,
      },
      {
        startX: Math.max(0, tipInner.x),
        startY: tipInner.y + 1,
        ctrlX: Math.max(0, W - 8.5 * plumeEase),
        ctrlY: Math.max(1, tipInner.y - 8.0 * impact * plumeEase),
        endX: Math.max(0, W - 18.5 * plumeEase),
        endY: Math.max(2, tipInner.y - 10.0 * impact * plumeEase),
        alpha: Math.min(0.95, impact * 0.84 * plumeEase),
        width: 1.55 * impact * plumeEase,
      },
      {
        startX: Math.max(0, tipEnd.x - 2.5),
        startY: tipEnd.y + 2,
        ctrlX: Math.max(0, W - 13.5 * plumeEase),
        ctrlY: Math.max(1, tipEnd.y - 5.5 * impact * plumeEase),
        endX: Math.max(0, W - 25 * plumeEase),
        endY: Math.max(2, tipEnd.y - 6.2 * impact * plumeEase),
        alpha: Math.min(0.95, impact * 0.72 * plumeEase),
        width: 1.12 * impact * plumeEase,
      },
    );
  }

  return {
    width: W,
    height: H,
    state,
    front,
    back,
    rightSplashPlumes,
  };
}

export function createWaterParticleSystem(width: number, _height: number): WaterParticleSystem {
  const W = Math.max(1, width);
  const minX = 0.04 * W;
  const maxX = 0.96 * W;
  const system: WaterParticleSystem = {
    bubbles: [],
    droplets: [],
    emitAccumulator: 0,
    nextSeed: 0x5f3759df,
  };

  for (let i = 0; i < BUBBLE_COUNT; i += 1) {
    const baseX = (0.12 + nextUnitRandom(system) * 0.76) * W;
    const maxHalfSpan = Math.max(0, Math.min(baseX - minX, maxX - baseX));
    const travelSpan = Math.min((0.12 + nextUnitRandom(system) * 0.14) * W, maxHalfSpan * 2);
    const baseDepthRatio = 0.30 + nextUnitRandom(system) * 0.44;
    const phase = nextUnitRandom(system) * TAU;
    const wobbleHarmonic = nextUnitRandom(system) < 0.5 ? 2 : 3;

    system.bubbles.push({
      baseX,
      travelSpan,
      x: clamp(baseX - 0.5 * travelSpan, minX, maxX),
      radius: 1.2 + nextUnitRandom(system) * 1.7,
      baseDepthRatio,
      depthRatio: clamp(baseDepthRatio + Math.sin(phase) * 0.05, 0.26, 0.78),
      phase,
      wobbleHarmonic,
    });
  }

  for (let i = 0; i < DROPLET_POOL_SIZE; i += 1) {
    system.droplets.push({
      active: false,
      x: 0,
      y: 0,
      vx: 0,
      vy: 0,
      radius: 1.2,
      age: 0,
      maxAge: 0.7,
    });
  }

  return system;
}

export function stepWaterParticleSystem(
  system: WaterParticleSystem,
  width: number,
  height: number,
  surface: WaterSurfaceSample,
  dtSeconds: number,
): void {
  const W = Math.max(1, width);
  const H = Math.max(1, height);
  const dt = Number.isFinite(dtSeconds) ? clamp(dtSeconds, 0, 0.05) : 0;

  const minX = 0.04 * W;
  const maxX = 0.96 * W;

  for (const bubble of system.bubbles) {
    bubble.x = clamp(
      bubble.baseX + (surface.state.surgePosition - 0.5) * bubble.travelSpan,
      minX,
      maxX,
    );
    bubble.depthRatio = clamp(
      bubble.baseDepthRatio + Math.sin(surface.state.theta * bubble.wobbleHarmonic + bubble.phase) * 0.05,
      0.26,
      0.78,
    );
  }

  if (dt <= 0) return;

  if (surface.state.rightWallImpact > 0.38) {
    system.emitAccumulator += dt * (10 + 18 * surface.state.rightWallImpact);
    const rightTipY = surface.front[surface.front.length - 1]?.y ?? H * 0.4;
    while (system.emitAccumulator >= 1) {
      system.emitAccumulator -= 1;
      const droplet = system.droplets.find((item) => !item.active);
      if (!droplet) break;
      droplet.active = true;
      droplet.x = Math.max(0, W - (2 + nextUnitRandom(system) * 8));
      droplet.y = clamp(rightTipY + nextUnitRandom(system) * 6, 1, H - 1);
      droplet.vx = -(10 + nextUnitRandom(system) * 34);
      droplet.vy = -(24 + nextUnitRandom(system) * 32);
      droplet.radius = 0.9 + nextUnitRandom(system) * 1.3;
      droplet.age = 0;
      droplet.maxAge = 0.50 + nextUnitRandom(system) * 0.40;
    }
  } else {
    system.emitAccumulator = 0;
  }

  for (const droplet of system.droplets) {
    if (!droplet.active) continue;
    droplet.vy += 118 * dt;
    droplet.x += droplet.vx * dt;
    droplet.y += droplet.vy * dt;
    droplet.age += dt;
    if (droplet.age >= droplet.maxAge || droplet.x < 0 || droplet.x > W || droplet.y > H) {
      droplet.active = false;
    }
  }
}
