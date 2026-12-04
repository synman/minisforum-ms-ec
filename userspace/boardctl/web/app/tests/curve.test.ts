// Pure curve rules: the policy.py mirror, the drag and nudge snapping, and the 300-seed fuzz (P3).
import { describe, expect, it } from "vitest";
import { curveFault, diffRows, nudgePoint, placePoint, type Bounds, type Point } from "@/lib/curve";

const BOUNDS: Bounds = { min: 0, max: 200 };

function rng(seed: number): () => number {
  let s = seed >>> 0;
  return () => {
    s = (s + 0x6d2b79f5) >>> 0;
    let t = s;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function randomCurve(r: () => number): Point[] {
  const n = 2 + Math.floor(r() * 5);
  const xs = new Set<number>();
  while (xs.size < n) xs.add(Math.floor(r() * 101));
  return [...xs].sort((a, b) => a - b).map((x) => [x, Math.floor(r() * 201)] as Point);
}

describe("curveFault mirrors policy.py _check_curve", () => {
  const good = { input: "ec/temp_cpu", points: [[30, 40], [95, 200]] };
  it("accepts a valid curve", () => {
    expect(curveFault(good, BOUNDS)).toBeNull();
  });
  it("refuses the same faults policy.py refuses", () => {
    expect(curveFault({ ...good, points: [[30, 40]] }, BOUNDS)).not.toBeNull();
    expect(curveFault({ ...good, points: [[30, 40], [30, 41]] }, BOUNDS)).not.toBeNull();
    expect(curveFault({ ...good, points: [[30, 40.5], [60, 41]] }, BOUNDS)).not.toBeNull();
    expect(curveFault({ ...good, input: "cpu" }, BOUNDS)).not.toBeNull();
    expect(curveFault({ ...good, hysteresis: -1 }, BOUNDS)).not.toBeNull();
    expect(curveFault({ ...good, extra: 1 }, BOUNDS)).not.toBeNull();
    expect(curveFault({ ...good, points: [[30, 201], [60, 1]] }, BOUNDS)).not.toBeNull();
  });
});

describe("placePoint and nudgePoint snap and never break the curve", () => {
  it("snaps x to whole degrees and y to whole PWM steps", () => {
    const next = placePoint([[30, 40], [60, 120], [90, 200]], 1, 61.4, 99.6, BOUNDS);
    expect(next[1]).toEqual([61, 100]);
  });
  it("keeps x strictly between its neighbours", () => {
    const next = placePoint([[30, 40], [60, 120], [61, 200]], 1, 90, 10, BOUNDS);
    expect(next[1][0]).toBe(60);
    expect(curveFault({ input: "a/b", points: next }, BOUNDS)).toBeNull();
  });
  it("clamps y to the actuator range", () => {
    expect(placePoint([[30, 40], [60, 120]], 0, 30, -50, BOUNDS)[0][1]).toBe(0);
    expect(placePoint([[30, 40], [60, 120]], 1, 60, 900, BOUNDS)[1][1]).toBe(200);
  });
  it("returns the points unchanged when there is no whole degree left", () => {
    // neighbours 30 and 31 leave no whole degree between them: lo 31 is above hi 30, the guard's own case
    const pts: Point[] = [[30, 40], [30.5, 50], [31, 60]];
    expect(placePoint(pts, 1, 99, 120, BOUNDS)).toBe(pts);
  });
  it("nudges one step per key press", () => {
    expect(nudgePoint([[30, 40], [60, 120]], 1, -1, 0, BOUNDS)[1]).toEqual([59, 120]);
    expect(nudgePoint([[30, 40], [60, 120]], 0, 0, 1, BOUNDS)[0]).toEqual([30, 41]);
  });
});

describe("P3: 300 seeds of drags and nudges never break _check_curve", () => {
  it("has 0 failing seeds", () => {
    let failing = 0;
    for (let seed = 1; seed <= 300; seed++) {
      const r = rng(seed);
      let pts = randomCurve(r);
      const bounds = BOUNDS;
      if (curveFault({ input: "a/b", points: pts }, bounds) !== null) {
        failing++;
        continue;
      }
      for (let step = 0; step < 40; step++) {
        const i = Math.floor(r() * pts.length);
        pts = r() < 0.5
          ? placePoint(pts, i, r() * 160 - 30, r() * 600 - 200, bounds)
          : nudgePoint(pts, i, Math.floor(r() * 7) - 3, Math.floor(r() * 7) - 3, bounds);
        if (curveFault({ input: "a/b", points: pts }, bounds) !== null) {
          failing++;
          break;
        }
      }
    }
    expect(failing).toBe(0);
  });
});

describe("diffRows", () => {
  it("marks changed points and shows added points", () => {
    const rows = diffRows([[30, 40], [60, 120]], [[30, 40], [61, 120], [90, 200]]);
    expect(rows.map((r) => r.changed)).toEqual([false, true, true]);
    expect(rows[2].old).toBeNull();
  });
});
