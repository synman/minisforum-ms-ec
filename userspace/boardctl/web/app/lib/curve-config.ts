// The active policy profile's curve for one actuator key, and the one config_put that writes it.
// Pure: nothing here sends anything. curveFault (lib/curve.ts) mirrors policy.py _check_curve.

import { asObject, canonicalJson, text } from "@/lib/board-model";
import { curveFault, type Bounds, type Point } from "@/lib/curve";

export type Curve = { input: string; points: Point[]; hysteresis?: number; hold_s?: number };

type Obj = Record<string, unknown>;

// The fields the curve dialog edits. Any other field of an existing entry is kept on a write.
const EDITED = ["input", "points", "hysteresis", "hold_s"];

function isObject(v: unknown): v is Obj {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function pairsOf(v: unknown): Point[] {
  if (!Array.isArray(v)) return [];
  return v.flatMap((p) => (Array.isArray(p) && typeof p[0] === "number" && typeof p[1] === "number" ? [[p[0], p[1]] as Point] : []));
}

/**
 * The active profile's entry for `key`. `profile` is null unless `clients.policy.profile` names an object in
 * `profiles`; `curve` is null when that profile has no entry for `key` or the entry has no string input.
 */
export function activeCurve(doc: unknown, key: string): { profile: string | null; curve: Curve | null } {
  const policy = asObject(asObject(asObject(doc).clients).policy);
  const profile = text(policy.profile);
  const table = profile === null ? undefined : asObject(policy.profiles)[profile];
  if (profile === null || !isObject(table)) return { profile: null, curve: null };
  const entry = table[key];
  if (!isObject(entry) || typeof entry.input !== "string") return { profile, curve: null };
  const curve: Curve = { input: entry.input, points: pairsOf(entry.points) };
  if (typeof entry.hysteresis === "number") curve.hysteresis = entry.hysteresis;
  if (typeof entry.hold_s === "number") curve.hold_s = entry.hold_s;
  return { profile, curve };
}

/**
 * The whole-entry config_put that sets the active profile's entry for `key` to `curve`, on a copy of `doc`.
 * The entry is replaced whole, except that fields the dialog does not edit are kept. Null when the
 * doc is not an object or names no active profile.
 */
export function curveWriteBody(doc: unknown, expect: unknown, key: string, curve: Curve): string | null {
  if (!isObject(doc)) return null;
  const { profile } = activeCurve(doc, key);
  if (profile === null) return null;
  const next = structuredClone(doc) as Obj;
  const table = asObject(asObject(asObject(asObject(next.clients).policy).profiles)[profile]);
  const kept = Object.fromEntries(Object.entries(asObject(table[key])).filter(([k]) => !EDITED.includes(k)));
  table[key] = {
    ...kept,
    input: curve.input,
    points: curve.points,
    ...(curve.hysteresis === undefined ? {} : { hysteresis: curve.hysteresis }),
    ...(curve.hold_s === undefined ? {} : { hold_s: curve.hold_s }),
  };
  return canonicalJson({ op: "config_put", doc: next, expect });
}

/** A new curve for an actuator with no entry: two points across its whole range, input still to be chosen. */
export function newCurve(bounds: Bounds): Curve {
  return { input: "", points: [[40, bounds.min], [80, bounds.max]] };
}

/**
 * The first problem with an edited curve, or null when it may be previewed. curveFault checks input for '/'
 * before anything else, so it already reports the input problem.
 */
export function curveProblem(curve: Curve, bounds: Bounds): string | null {
  return curveFault({ ...curve }, bounds);
}

/** The Curve button's label: Edit curve when the active profile has a curve for `key`, else View curve (spec §5). */
export function curveButtonLabel(doc: unknown, key: string): string {
  return activeCurve(doc, key).curve === null ? "View curve" : "Edit curve";
}
