// View-models for the pages beyond Overview. Same contract as board-model.ts: every accessor takes
// unknown input and never throws. Write bodies are built here so the preview and the POST are one string.
import { actuatorRows, asObject, canonicalJson, CPU_PACKAGE_TEMP, cpuPackageDraws, DASH, finiteNumber, fmt, splitRows, text, type ActuatorRow } from "./board-model";
import type { Bounds, Point } from "./curve";

type Obj = Record<string, unknown>;

function asArray(v: unknown): unknown[] {
  return Array.isArray(v) ? v : [];
}

/** Readings whose id starts with `prefix`, as [key, shown value] pairs in key order. */
export function readingRows(list: unknown, prefix: string): { key: string; value: string }[] {
  const readings = asObject(asObject(list).readings);
  return Object.keys(readings)
    .filter((k) => k.startsWith(prefix))
    .sort()
    .map((k) => ({ key: k, value: fmt(readings[k]) }));
}

/** Actuator rows whose key starts with `prefix`. */
export function actuatorsWith(list: unknown, status: unknown, prefix: string): ActuatorRow[] {
  return actuatorRows(list, status).filter((a) => a.key.startsWith(prefix));
}

export function boundsOf(list: unknown, key: string): Bounds | null {
  const a = asObject(asObject(asObject(list).actuators)[key]);
  const min = finiteNumber(a.min);
  const max = finiteNumber(a.max);
  return min === null || max === null ? null : { min, max };
}

// ---- power budget ----

// The budget rule in budget.py: B + A + P2 <= budget_w. PL1 is never in the sum.
export const BUDGET_SUM_KEYS = ["nvml-gpu/blackwell_power_limit_w", "nvml-gpu/ada_power_limit_w", "cpu-power/pl2_w"];

export function powerModel(status: unknown, list: unknown, doc: unknown) {
  const budget = asObject(asObject(status).budget);
  const rows = splitRows(status, list);
  const limitSum = sumIfAll(BUDGET_SUM_KEYS.map((k) => rows.find((r) => r.key === k)?.limit ?? null));
  const drawSum = sumIfAll(BUDGET_SUM_KEYS.map((k) => rows.find((r) => r.key === k)?.draw ?? null));
  const cap = finiteNumber(asObject(doc).budget_w);
  return {
    state: text(budget.state) ?? DASH,
    reason: text(budget.reason) ?? DASH,
    rows,
    limitSum,
    drawSum,
    boardDraw: boardDrawComplete(list),
    cap,
  };
}

/** The sum when every part is numeric, else null: a partial sum is never shown as a whole one. */
function sumIfAll(values: (number | null)[]): number | null {
  return values.every((n): n is number => n !== null) ? values.reduce((a, b) => a + b, 0) : null;
}

/** Board draw when the Blackwell and Ada draws and at least one CPU package draw are all present, else null. */
export function boardDrawComplete(list: unknown): number | null {
  const readings = asObject(asObject(list).readings);
  const gpu = [finiteNumber(readings["nvml-gpu/blackwell_power_draw_w"]), finiteNumber(readings["nvml-gpu/ada_power_draw_w"])];
  const cpu = cpuPackageDraws(readings);
  return cpu.length === 0 ? null : sumIfAll([...gpu, cpu.reduce((a, b) => a + b, 0)]);
}

// ---- GPUs ----

/** Whole number as text, or DASH when the value is missing or not numeric. */
export function wholeOrDash(v: unknown): string {
  const n = finiteNumber(v);
  return n === null ? DASH : String(Math.round(n));
}

/** The shown value with its unit appended, or DASH when the value is DASH. */
export function withUnit(shown: string, unit: string): string {
  return shown === DASH ? DASH : `${shown}${unit}`;
}

/** P0=P2 when the offset states match, P0≠P2 when they differ, DASH when the flag is missing. */
export function differText(v: unknown): string {
  const n = finiteNumber(v);
  return n === null ? DASH : n === 0 ? "P0=P2" : "P0≠P2";
}

type GpuCard = {
  name: string;
  prefixes: readonly string[];
  clocks: readonly { label: string; key: string; unit: string }[];
  differ: string | null;
};

export const GPU_CARDS: readonly GpuCard[] = [
  {
    name: "Blackwell",
    prefixes: ["nvml-gpu/blackwell_", "nvml-fan/blackwell_"],
    clocks: [
      { label: "gfx clock", key: "nvml-gpu/blackwell_gfx_clock_mhz", unit: " MHz" },
      { label: "mem clock", key: "nvml-gpu/blackwell_mem_clock_mhz", unit: " MHz" },
    ],
    differ: "nvml-gpu/blackwell_offset_states_differ",
  },
  {
    name: "Ada",
    prefixes: ["nvml-gpu/ada_", "nvml-fan/ada_"],
    clocks: [
      { label: "gfx clock", key: "nvml-gpu/ada_gfx_clock_mhz", unit: " MHz" },
      { label: "mem clock", key: "nvml-gpu/ada_mem_clock_mhz", unit: " MHz" },
    ],
    differ: "nvml-gpu/ada_offset_states_differ",
  },
  {
    name: "B70",
    prefixes: ["xe-b70/", "xe-b70-power/", "xe-b70-oc/"],
    clocks: [
      { label: "gt clock", key: "xe-b70-power/gt_act_mhz", unit: " MHz" },
      { label: "power cap", key: "xe-b70-power/power_cap_w", unit: " W" },
    ],
    differ: null,
  },
];

export function gpuCard(list: unknown, status: unknown, card: GpuCard) {
  const readings = asObject(asObject(list).readings);
  const actuators = actuatorRows(list, status).filter((a) => card.prefixes.some((p) => a.key.startsWith(p)));
  const offsets = actuators.filter((a) => a.key.includes("offset"));
  const vbios = card.prefixes.flatMap((p) => readingRows(list, p)).filter((r) => /vbios/i.test(r.key));
  const clocks = card.clocks.map((c) => ({ label: c.label, value: withUnit(wholeOrDash(readings[c.key]), c.unit) }));
  const differ = card.differ === null ? null : differText(readings[card.differ]);
  return { name: card.name, actuators, offsets, vbios, clocks, differ };
}

// ---- CPU ----

export function cpuModel(status: unknown, list: unknown) {
  const readings = asObject(asObject(list).readings);
  const pl = actuatorRows(list, status).filter((a) => /^cpu-power\/pl[12]_w$/.test(a.key));
  const pkgs = cpuPackageDraws(readings);
  return {
    packageC: wholeOrDash(readings[CPU_PACKAGE_TEMP]),
    packageW: pkgs.length === 0 ? DASH : wholeOrDash(pkgs.reduce((a, b) => a + b, 0)),
    limits: pl,
    freq: Object.keys(readings).filter((k) => /freq/i.test(k)).sort().map((k) => ({ key: k, value: fmt(readings[k]) })),
  };
}

// ---- EcoFlow ----

export function ecoflowModel(status: unknown, list: unknown) {
  const readings = asObject(asObject(list).readings);
  return {
    inputW: wholeOrDash(readings["ecoflow/input_watts"]),
    batteryPct: wholeOrDash(readings["ecoflow/soc_percent"]),
    actuators: actuatorsWith(list, status, "ecoflow/"),
  };
}

// ---- plugins ----

export type PluginRow = { name: string; state: string; error: string; keys: string; enable: boolean };

export function pluginRows(status: unknown, list: unknown): PluginRow[] {
  const plugins = asObject(asObject(status).plugins);
  const actuators = Object.keys(asObject(asObject(list).actuators));
  return Object.keys(plugins).map((name) => {
    const p = asObject(plugins[name]);
    const state = text(p.state) ?? DASH;
    const keys = actuators.filter((k) => k.startsWith(`${name}/`));
    return {
      name,
      state,
      error: text(p.error) ?? "",
      keys: keys.length === 0 ? DASH : keys.join(", "),
      // Turning a plugin on is what a switch does when it is off or skipped; any other state turns it off.
      enable: state === "off" || state === "skipped",
    };
  });
}

/** The exact object a plugin switch sends. The preview and the POST use this one string. */
export function pluginBody(name: string, enable: boolean): string {
  return canonicalJson({ op: "plugin", name, enabled: enable });
}

// ---- journal ----

/** The journal rows status carries, or null when it carries none. */
export function journalRows(status: unknown): Obj[] | null {
  const s = asObject(status);
  if (Array.isArray(s.journal)) return s.journal.map(asObject);
  if (Array.isArray(s.recent)) return s.recent.map(asObject);
  return null;
}

export function journalMatches(row: Obj, filter: string): boolean {
  return filter === "" || JSON.stringify(row).toLowerCase().includes(filter.toLowerCase());
}

// ---- config and policy curves ----

export type CurveEntry = { key: string; curve: Obj; points: Point[] };

/** The active profile's curves from the config doc, or null when the doc has no policy section. */
export function policyCurves(doc: unknown): { profile: string; curves: CurveEntry[] } | null {
  const policy = asObject(asObject(asObject(doc).clients).policy);
  const profile = text(policy.profile);
  const profiles = asObject(policy.profiles);
  if (profile === null || !(profile in profiles)) return null;
  const table = asObject(profiles[profile]);
  const curves = Object.keys(table).map((key) => {
    const curve = asObject(table[key]);
    const points = asArray(curve.points).flatMap((p) =>
      Array.isArray(p) && typeof p[0] === "number" && typeof p[1] === "number" ? [[p[0], p[1]] as Point] : [],
    );
    return { key, curve, points };
  });
  return { profile, curves };
}

/**
 * The whole-entry config_put for one curve: the fetched doc with exactly that curve's points replaced.
 * Null when the doc has no such curve, so nothing is built from a shape it cannot edit.
 */
export function configPutBody(doc: unknown, expect: unknown, profile: string, key: string, points: Point[]): string | null {
  const d = asObject(doc);
  const table = asObject(asObject(asObject(asObject(d.clients).policy).profiles)[profile]);
  const old = table[key];
  if (typeof old !== "object" || old === null || Array.isArray(old)) return null;
  const next = structuredClone(d) as Obj;
  const nextTable = asObject(asObject(asObject(asObject(next.clients).policy).profiles)[profile]);
  nextTable[key] = { ...(old as Obj), points };
  return canonicalJson({ op: "config_put", doc: next, expect });
}

export function alertRows(doc: unknown): { name: string; rule: string }[] {
  const alerts = asObject(asObject(asObject(doc).clients).alerts);
  return Object.keys(alerts).sort().map((name) => ({ name, rule: JSON.stringify(alerts[name]) ?? DASH }));
}

/** Whether a refused write says the config entry moved since it was read (the stale-expect refusal). */
export function isStaleRefusal(error: string | null): boolean {
  return error !== null && /changed since it was read/.test(error);
}

/** The doc and expect signature from GET /api/board/config. Both are null when the entry is absent. */
export function configOf(body: unknown): { doc: unknown; expect: unknown } {
  const o = asObject(body);
  return { doc: o.doc ?? null, expect: o.expect ?? null };
}
