// View-models for the pages beyond Overview. Same contract as board-model.ts: every accessor takes
// unknown input and never throws. Write bodies are built here so the preview and the POST are one string.
import { actuatorRows, asObject, boardDrawW, budgetLimitSum, canonicalJson, CPU_PACKAGE_TEMP, cpuPackageDraws, DASH, finiteNumber, fmt, splitRows, text, type ActuatorRow } from "./board-model";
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


export function powerModel(status: unknown, list: unknown, doc: unknown) {
  const budget = asObject(asObject(status).budget);
  const rows = splitRows(status, list);
  const limitSum = budgetLimitSum(rows);
  const cap = finiteNumber(asObject(doc).budget_w);
  const readings = asObject(asObject(list).readings);
  return {
    state: text(budget.state) ?? DASH,
    reason: text(budget.reason) ?? DASH,
    rows,
    limitSum,
    boardDraw: boardDrawW(list),
    cap,
    b70: { limit: finiteNumber(readings["xe-b70-power/power_cap_w"]), draw: finiteNumber(readings["xe-b70-power/power_draw_w"]) },
  };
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
      { label: "power draw", key: "xe-b70-power/power_draw_w", unit: " W" },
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

/** The journal entries of a daemon journal reply, newest first, or null when it carries no entries array. */
export function journalRows(reply: unknown): Obj[] | null {
  const entries = asObject(reply).entries;
  return Array.isArray(entries) ? entries.map(asObject).reverse() : null;
}

const NO_TIME = "--:--:--";

/** One journal entry as a line: time, event, key or name, old→new, (reason), source. */
export function journalLine(entry: unknown): string {
  const e = asObject(entry);
  const show = (v: unknown): string => (typeof v === "string" ? v : JSON.stringify(v));
  const present = (v: unknown): boolean => v !== undefined && v !== null;
  const ts = finiteNumber(e.ts);
  const time = ts === null ? NO_TIME : new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York",
    hourCycle: "h23",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  }).format(new Date(ts * 1000));
  const name = present(e.key) ? e.key : e.name;
  const arrow = present(e.old) || present(e.new) ? `${present(e.old) ? show(e.old) : ""}→${present(e.new) ? show(e.new) : ""}` : null;
  const parts = [
    time,
    present(e.event) ? show(e.event) : null,
    present(name) ? show(name) : null,
    arrow,
    present(e.reason) ? `(${show(e.reason)})` : null,
    present(e.source) ? show(e.source) : null,
  ];
  return parts.filter((p): p is string => p !== null).join(" ");
}

export function journalMatches(row: Obj, filter: string): boolean {
  return filter === "" || JSON.stringify(row).toLowerCase().includes(filter.toLowerCase());
}

// ---- config and policy curves ----

export type CurveEntry = { key: string; curve: Obj; points: Point[] };

/** The [x, y] pairs of a curve's points array; anything that is not a numeric pair is dropped. */
function pointsOf(v: unknown): Point[] {
  return asArray(v).flatMap((p) =>
    Array.isArray(p) && typeof p[0] === "number" && typeof p[1] === "number" ? [[p[0], p[1]] as Point] : [],
  );
}

/** The active profile's curves from the config doc, or null when the doc has no policy section. */
export function policyCurves(doc: unknown): { profile: string; curves: CurveEntry[] } | null {
  const policy = asObject(asObject(asObject(doc).clients).policy);
  const profile = text(policy.profile);
  const profiles = asObject(policy.profiles);
  if (profile === null || !(profile in profiles)) return null;
  const table = asObject(profiles[profile]);
  const curves = Object.keys(table).map((key) => {
    const curve = asObject(table[key]);
    return { key, curve, points: pointsOf(curve.points) };
  });
  return { profile, curves };
}

// ---- curve ownership ----

export type Owner = "fans" | "gpus" | "cpu" | "ecoflow" | "plugins";

const OWNER_PREFIXES: readonly [string, Owner][] = [
  ["ec/", "fans"], ["nvml-fan/", "fans"],
  ["nvml-gpu/", "gpus"], ["nvbios/", "gpus"], ["xe-b70-power/", "gpus"], ["xe-b70-oc/", "gpus"],
  ["cpu-power/", "cpu"], ["cpu-power-mmio/", "cpu"], ["cpu-freq/", "cpu"],
  ["ecoflow/", "ecoflow"],
];

/** The page that owns an actuator key. Only the B70 fan duty key is exact; the rest of xe-b70/ is a plugin's. */
export function ownerOf(key: string): Owner {
  if (key === "xe-b70/fan") return "fans";
  const hit = OWNER_PREFIXES.find(([prefix]) => key.startsWith(prefix));
  return hit === undefined ? "plugins" : hit[1];
}

// ---- curves listed on a page ----

/** Request kinds under which a curve drives its key. Any other kind (override, target, budget) holds the key. */
const DRIVEN_KINDS: readonly string[] = ["none", "transient", "hold"];

/**
 * Why the policy does not drive a curve on `key`, or null when it does. A key with no request is not managed, and
 * policy.py skips it ("not managed; skipped"); any kind outside DRIVEN_KINDS holds the key.
 */
export function notDriven(status: unknown, key: string): string | null {
  const kind = text(asObject(asObject(asObject(status).requests)[key]).kind);
  if (kind === null) return "not driven: not managed";
  return DRIVEN_KINDS.includes(kind) ? null : `not driven: ${kind}`;
}

export type PageCurve = {
  profile: string;
  active: boolean;
  key: string;
  input: string;
  points: Point[];
  hysteresis?: number;
  hold_s?: number;
  kind: string | null;
  notDriven: string | null;
};

/**
 * Every curve of every profile whose key `keep` accepts. The active profile comes first, then the others by name;
 * keys are sorted within each profile. `kind` is the key's request kind (null when it has no request).
 */
export function pageCurves(doc: unknown, status: unknown, keep: (key: string) => boolean): PageCurve[] {
  const policy = asObject(asObject(asObject(doc).clients).policy);
  const active = text(policy.profile);
  const profiles = asObject(policy.profiles);
  const requests = asObject(asObject(status).requests);
  const names = Object.keys(profiles).sort();
  const ordered = active !== null && names.includes(active) ? [active, ...names.filter((n) => n !== active)] : names;
  return ordered.flatMap((profile) => {
    const table = asObject(profiles[profile]);
    return Object.keys(table).sort().filter(keep).map((key) => {
      const curve = asObject(table[key]);
      const kind = text(asObject(requests[key]).kind);
      return {
        profile,
        active: profile === active,
        key,
        input: text(curve.input) ?? DASH,
        points: pointsOf(curve.points),
        hysteresis: finiteNumber(curve.hysteresis) ?? undefined,
        hold_s: finiteNumber(curve.hold_s) ?? undefined,
        kind,
        notDriven: notDriven(status, key),
      };
    });
  });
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

/** The packet budget's four keys (budget.py KEYS). The daemon manages them only as a whole group: a partial group manages none. */
export const BUDGET_GROUP = [
  "nvml-gpu/blackwell_power_limit_w",
  "nvml-gpu/ada_power_limit_w",
  "cpu-power/pl1_w",
  "cpu-power/pl2_w",
] as const;

/** Whether `key` is one of the packet budget's four keys. */
export const inGroup = (key: string) => (BUDGET_GROUP as readonly string[]).includes(key);

/** Whether the config's `manage` list claims `key`, as the daemon reads it: a budget key only when all four are listed. */
export function isManaged(doc: unknown, key: string): boolean {
  const manage = asObject(doc).manage;
  if (!Array.isArray(manage)) return false;
  return inGroup(key) ? BUDGET_GROUP.every((k) => manage.includes(k)) : manage.includes(key);
}

/**
 * The whole-entry config_put that appends `key` to `manage` (order kept; a missing `manage` counts as []). A budget
 * key appends every missing key of its group, since the daemon refuses a partial group.
 * Null when the key is already claimed, the doc is not an object, or `manage` is present but not a list.
 */
export function takeControlBody(doc: unknown, expect: unknown, key: string): string | null {
  if (typeof doc !== "object" || doc === null || Array.isArray(doc)) return null;
  if (isManaged(doc, key)) return null;
  const next = structuredClone(doc) as Obj;
  const manage = next.manage === undefined ? [] : next.manage;
  if (!Array.isArray(manage)) return null;
  const wanted = inGroup(key) ? [...BUDGET_GROUP] : [key];
  next.manage = [...manage, ...wanted.filter((k) => !manage.includes(k))];
  return canonicalJson({ op: "config_put", doc: next, expect });
}
