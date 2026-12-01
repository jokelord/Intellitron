import { test } from "node:test";
import assert from "node:assert/strict";

import {
  DEFAULT_WATER_SAMPLE_COUNT,
  WATER_CYCLE_PERIOD_SECONDS,
  computeWaterFlowState,
  createWaterParticleSystem,
  sampleWaterSurface,
  stepWaterParticleSystem,
} from "./water-wave-simulation.ts";

test("water flow state is periodic over WATER_CYCLE_PERIOD_SECONDS", () => {
  const start = computeWaterFlowState(0);
  const fullCycle = computeWaterFlowState(WATER_CYCLE_PERIOD_SECONDS);

  assert.ok(Math.abs(start.theta - fullCycle.theta) < 1e-12);
  assert.ok(Math.abs(start.surgePosition - fullCycle.surgePosition) < 1e-12);
  assert.ok(Math.abs(start.flowVelocity - fullCycle.flowVelocity) < 1e-12);
  assert.ok(Math.abs(start.advectedPhase - fullCycle.advectedPhase) < 1e-12);
  assert.ok(Math.abs(start.tiltFactor - fullCycle.tiltFactor) < 1e-12);
  assert.ok(Math.abs(start.rightWallImpact - fullCycle.rightWallImpact) < 1e-12);
  assert.ok(Math.abs(start.leftWallRebound - fullCycle.leftWallRebound) < 1e-12);
});

test("water flow advances rightward on (0, T/2) and reverses leftward on (T/2, T)", () => {
  const T = WATER_CYCLE_PERIOD_SECONDS;
  const f1 = computeWaterFlowState(T * 0.15);
  const f2 = computeWaterFlowState(T * 0.35);
  assert.ok(f1.flowVelocity > 0);
  assert.ok(f2.flowVelocity > 0);
  assert.ok(f2.advectedPhase > f1.advectedPhase);

  const b1 = computeWaterFlowState(T * 0.65);
  const b2 = computeWaterFlowState(T * 0.85);
  assert.ok(b1.flowVelocity < 0);
  assert.ok(b2.flowVelocity < 0);
  assert.ok(b2.advectedPhase < b1.advectedPhase);
});

test("surface tilts smoothly, produces crest foam, and lifts right wall with splash plumes on impact", () => {
  const W = 480;
  const H = 40;
  const T = WATER_CYCLE_PERIOD_SECONDS;

  // Near theta = 0.38 rad (~0.06 * T), tiltFactor ~ +1, so left side is deeper (lower y) than right side.
  const tiltSample = sampleWaterSurface(W, H, T * 0.06, DEFAULT_WATER_SAMPLE_COUNT);
  assert.equal(tiltSample.front.length, DEFAULT_WATER_SAMPLE_COUNT + 1);
  assert.equal(tiltSample.back.length, DEFAULT_WATER_SAMPLE_COUNT + 1);
  assert.equal(tiltSample.front[0].x, 0);
  assert.equal(tiltSample.front[DEFAULT_WATER_SAMPLE_COUNT].x, W);
  assert.ok(tiltSample.state.tiltFactor > 0.9);

  const leftAvgY =
    tiltSample.front.slice(0, 20).reduce((sum, pt) => sum + pt.y, 0) / 20;
  const rightAvgY =
    tiltSample.front.slice(-20).reduce((sum, pt) => sum + pt.y, 0) / 20;
  assert.ok(leftAvgY < rightAvgY, `expected left surface higher (${leftAvgY}) than right (${rightAvgY})`);

  // Peak right-wall impact happens around theta = PI + 0.14 (~(0.5 + 0.14/(2*PI))*T)
  const impactTime = ((Math.PI + 0.14) / (Math.PI * 2)) * T;
  const impactSample = sampleWaterSurface(W, H, impactTime, DEFAULT_WATER_SAMPLE_COUNT);
  assert.ok(impactSample.state.rightWallImpact > 0.95);
  assert.ok(impactSample.rightSplashPlumes.length === 3);
  for (const plume of impactSample.rightSplashPlumes) {
    assert.ok(plume.ctrlX >= W - 14 && plume.ctrlX <= W - 4);
    assert.ok(plume.endX >= W - 26 && plume.endX <= W - 10);
    assert.ok(plume.endY >= 2);
    assert.ok(plume.alpha > 0 && plume.alpha <= 0.95);
  }
  const rightTip = impactSample.front[impactSample.front.length - 1];
  assert.ok(rightTip.y < H * 0.45, `expected right wall run-up lift, got y=${rightTip.y}`);
  assert.ok(impactSample.front.some((pt) => pt.foamIntensity > 0));

  // Low impact near theta = 0.14 should produce no right splash plumes
  const calmImpactTime = (0.14 / (Math.PI * 2)) * T;
  const calmSample = sampleWaterSurface(W, H, calmImpactTime, DEFAULT_WATER_SAMPLE_COUNT);
  assert.ok(calmSample.state.rightWallImpact <= 0.10);
  assert.equal(calmSample.rightSplashPlumes.length, 0);
});

test("water particle system emits droplets during right-wall impact and keeps particles within bounds", () => {
  const W = 400;
  const H = 40;
  const T = WATER_CYCLE_PERIOD_SECONDS;
  const impactTime = ((Math.PI + 0.14) / (Math.PI * 2)) * T;
  const surface = sampleWaterSurface(W, H, impactTime);
  const system = createWaterParticleSystem(W, H);

  assert.equal(system.bubbles.length, 12);
  assert.equal(system.droplets.length, 18);
  assert.equal(system.droplets.filter((d) => d.active).length, 0);

  for (let step = 0; step < 12; step += 1) {
    stepWaterParticleSystem(system, W, H, surface, 0.03);
    for (const bubble of system.bubbles) {
      assert.ok(bubble.x >= 0.04 * W && bubble.x <= 0.96 * W);
      assert.ok(bubble.depthRatio >= 0.26 && bubble.depthRatio <= 0.78);
    }
    for (const droplet of system.droplets) {
      if (droplet.active) {
        assert.ok(droplet.x >= 0 && droplet.x <= W);
        assert.ok(droplet.y <= H);
        assert.ok(droplet.age < droplet.maxAge);
      }
    }
  }

  assert.ok(system.droplets.some((d) => d.active), "expected active droplets emitted on right-wall impact");
});

test("water surface and bubbles are seamlessly continuous across round boundaries and turnarounds", () => {
  const W = 800;
  const H = 48;
  const T = WATER_CYCLE_PERIOD_SECONDS;
  const eps = 1e-4;

  // Exact periodicity across t and t + T for multiple timestamps
  for (const t of [0.01, 0.7, 1.9, 3.1, 4.8, 6.19]) {
    const a = sampleWaterSurface(W, H, t);
    const b = sampleWaterSurface(W, H, t + T);
    for (let i = 0; i < a.front.length; i += 1) {
      assert.ok(Math.abs(a.front[i].x - b.front[i].x) < 1e-9);
      assert.ok(Math.abs(a.front[i].y - b.front[i].y) < 1e-9);
      assert.ok(Math.abs(a.front[i].foamIntensity - b.front[i].foamIntensity) < 1e-9);
      assert.ok(Math.abs(a.back[i].y - b.back[i].y) < 1e-9);
    }
  }

  // Round n end -> Round n+1 start (n=1, 2) and mid turnaround (T/2)
  for (const boundary of [T, 2 * T, T / 2]) {
    const before = sampleWaterSurface(W, H, boundary - eps);
    const after = sampleWaterSurface(W, H, boundary + eps);
    let maxDx = 0;
    let maxDy = 0;
    let maxBackDy = 0;
    let maxFoamDiff = 0;
    for (let i = 0; i < before.front.length; i += 1) {
      maxDx = Math.max(maxDx, Math.abs(before.front[i].x - after.front[i].x));
      maxDy = Math.max(maxDy, Math.abs(before.front[i].y - after.front[i].y));
      maxBackDy = Math.max(maxBackDy, Math.abs(before.back[i].y - after.back[i].y));
      maxFoamDiff = Math.max(maxFoamDiff, Math.abs(before.front[i].foamIntensity - after.front[i].foamIntensity));
    }
    assert.ok(maxDx < 0.05, `boundary=${boundary} maxDx=${maxDx}`);
    assert.ok(maxDy < 0.05, `boundary=${boundary} maxDy=${maxDy}`);
    assert.ok(maxBackDy < 0.05, `boundary=${boundary} maxBackDy=${maxBackDy}`);
    assert.ok(maxFoamDiff < 0.01, `boundary=${boundary} maxFoamDiff=${maxFoamDiff}`);
  }

  // Bubbles return cleanly to their round-start positions without wrap teleport
  const particles = createWaterParticleSystem(W, H);
  const startPositions = particles.bubbles.map((b) => b.x);
  const dt = 1 / 60;
  let prevSample = sampleWaterSurface(W, H, 0);
  let maxFrameStepY = 0;
  for (let frame = 1; frame <= Math.round((T * 2) / dt); frame += 1) {
    const t = frame * dt;
    const sample = sampleWaterSurface(W, H, t);
    stepWaterParticleSystem(particles, W, H, sample, dt);
    for (let i = 0; i < sample.front.length; i += 1) {
      maxFrameStepY = Math.max(maxFrameStepY, Math.abs(sample.front[i].y - prevSample.front[i].y));
    }
    prevSample = sample;
  }
  assert.ok(maxFrameStepY < 3.0, `maxFrameStepY=${maxFrameStepY}`);

  stepWaterParticleSystem(particles, W, H, sampleWaterSurface(W, H, T), dt);
  particles.bubbles.forEach((b, idx) => {
    assert.ok(Math.abs(b.x - startPositions[idx]) < 1e-6);
  });
});
