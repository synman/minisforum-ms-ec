// Policy curve rules for the web editor. curveFault mirrors policy.py _check_curve, and adds the
// actuator's min..max on every y. placePoint is the only way a drag or a nudge moves a point, so a
// point it returns always passes curveFault. Pure: nothing here sends anything.

export type Point = [number, number];
export type Bounds = { min: number; max: number };

const CURVE_FIELDS = ["input", "points", "hysteresis", "hold_s"];

function isNum(v: unknown): v is number {
  return typeof v === "number" && Number.isFinite(v);
}

/** The first rule a curve breaks, or null when it may be sent. `bounds` null skips the y range check. */
export function curveFault(curve: unknown, bounds: Bounds | null): string | null {
  if (typeof curve !== "object" || curve === null || Array.isArray(curve)) return "a curve must be an object";
  const c = curve as Record<string, unknown>;
  if (!("input" in c) || !("points" in c) || Object.keys(c).some((k) => !CURVE_FIELDS.includes(k))) {
    return "a curve needs input and points, and no other field";
  }
  if (typeof c.input !== "string" || !c.input.includes("/")) return "input must be a key containing '/'";
  const pts = c.points;
  if (!Array.isArray(pts) || pts.length < 2 || pts.length > 16) return "points must be 2 to 16 pairs";
  for (const p of pts) {
    if (!Array.isArray(p) || p.length !== 2 || !isNum(p[0]) || !Number.isInteger(p[1])) {
      return "each point is [x number, y int]";
    }
  }
  const xs = (pts as Point[]).map((p) => p[0]);
  if (xs.some((x, i) => i > 0 && x <= xs[i - 1])) return "x must strictly increase";
  if (c.hysteresis !== undefined && (!isNum(c.hysteresis) || c.hysteresis < 0)) {
    return "hysteresis must be a number >= 0";
  }
  if (c.hold_s !== undefined && (!isNum(c.hold_s) || c.hold_s < 0 || c.hold_s > 3600)) {
    return "hold_s must be a number from 0 to 3600";
  }
  if (bounds !== null && (pts as Point[]).some((p) => p[1] < bounds.min || p[1] > bounds.max)) {
    return "y is outside the actuator's range";
  }
  return null;
}

/**
 * Moves point `index` to (x, y). x snaps to a whole degree and stays strictly between its neighbours;
 * y snaps to a whole PWM step inside the actuator's range. A move with no legal x room returns the
 * points unchanged, so the result always passes curveFault.
 */
export function placePoint(points: Point[], index: number, x: number, y: number, bounds: Bounds): Point[] {
  if (index < 0 || index >= points.length || !Number.isFinite(x) || !Number.isFinite(y)) return points;
  const lo = index > 0 ? Math.floor(points[index - 1][0]) + 1 : -Infinity;
  const hi = index < points.length - 1 ? Math.ceil(points[index + 1][0]) - 1 : Infinity;
  const nx = Math.min(hi, Math.max(lo, Math.round(x)));
  if (!(nx >= lo && nx <= hi)) return points;
  const yLo = Math.ceil(bounds.min);
  const yHi = Math.floor(bounds.max);
  const ny = Math.min(yHi, Math.max(yLo, Math.round(y)));
  const next = points.map((p) => [p[0], p[1]] as Point);
  next[index] = [nx, ny];
  return next;
}

/** A keyboard nudge: the point moves by (dx, dy) through the same snapping as a drag. */
export function nudgePoint(points: Point[], index: number, dx: number, dy: number, bounds: Bounds): Point[] {
  if (index < 0 || index >= points.length) return points;
  return placePoint(points, index, points[index][0] + dx, points[index][1] + dy, bounds);
}

export type DiffRow = { index: number; old: Point | null; next: Point | null; changed: boolean };

/** Point-by-point comparison for the preview. A longer side shows the extra points as added or removed. */
export function diffRows(oldPts: Point[], nextPts: Point[]): DiffRow[] {
  const n = Math.max(oldPts.length, nextPts.length);
  return Array.from({ length: n }, (_, i) => {
    const o = oldPts[i] ?? null;
    const nx = nextPts[i] ?? null;
    return { index: i, old: o, next: nx, changed: o?.[0] !== nx?.[0] || o?.[1] !== nx?.[1] };
  });
}
