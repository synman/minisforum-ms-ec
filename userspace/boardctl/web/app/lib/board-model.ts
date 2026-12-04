// Pure view-model over the daemon's status and list replies. Every accessor tolerates missing
// fields, nulls, empty dicts and wrong types; nothing here throws.
export const DASH = "—";

type Obj = Record<string, unknown>;

export function asObject(v: unknown): Obj {
  return typeof v === "object" && v !== null && !Array.isArray(v) ? (v as Obj) : {};
}

export function finiteNumber(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

export function text(v: unknown): string | null {
  return typeof v === "string" && v !== "" ? v : null;
}

/** Stock is the actuator's `floor`. Shown as-is, never clamped or refused against. */
export function stockText(floor: unknown): string {
  const n = finiteNumber(floor);
  return n === null ? DASH : String(n);
}

export function rangeText(min: unknown, max: unknown, unit: unknown): string {
  const lo = finiteNumber(min);
  const hi = finiteNumber(max);
  if (lo === null || hi === null) return DASH;
  const u = text(unit);
  return `${lo}–${hi}${u ? ` ${u}` : ""}`;
}

export type ActuatorRow = {
  id: string;
  key: string;
  now: string;
  target: string;
  stock: string;
  range: string;
  source: string;
  min: number | null;
  max: number | null;
  floor: number | null;
  unit: string;
  value: number | null;
};

export function actuatorRows(list: unknown, status: unknown): ActuatorRow[] {
  const actuators = asObject(asObject(list).actuators);
  const requests = asObject(asObject(status).requests);
  return Object.keys(actuators).map((key) => {
    const a = asObject(actuators[key]);
    const req = asObject(requests[key]);
    const value = finiteNumber(a.value);
    return {
      id: key,
      key,
      now: value === null ? DASH : String(value),
      target: finiteNumber(req.value) === null ? DASH : String(req.value),
      stock: stockText(a.floor),
      range: rangeText(a.min, a.max, a.unit),
      source: text(a.owner) ?? DASH,
      min: finiteNumber(a.min),
      max: finiteNumber(a.max),
      floor: finiteNumber(a.floor),
      unit: text(a.unit) ?? "",
      value,
    };
  });
}

/** Draw for a budget split key, from the readings dict. Blackwell and Ada read their GPU
 *  power draw; CPU keys sum the RAPL package readings; anything else is unknown (—). */
export function splitDraw(key: string, readings: Obj): number | null {
  const lower = key.toLowerCase();
  if (lower === "blackwell" || lower === "ada") {
    return finiteNumber(readings[`nvml-gpu/${lower}_power_draw_w`]);
  }
  if (lower.startsWith("cpu")) {
    const packages = cpuPackageDraws(readings);
    return packages.length === 0 ? null : packages.reduce((a, b) => a + b, 0);
  }
  return null;
}

function cpuPackageDraws(readings: Obj): number[] {
  const out: number[] = [];
  for (const [k, v] of Object.entries(readings)) {
    const n = finiteNumber(v);
    if (n !== null && /^cpu\/rapl\.package.*\.power_w$/.test(k)) out.push(n);
  }
  return out;
}

export type SplitRow = { key: string; limit: number | null; draw: number | null };

export function splitRows(status: unknown, list: unknown): SplitRow[] {
  const split = asObject(asObject(asObject(status).budget).split);
  const readings = asObject(asObject(list).readings);
  return Object.keys(split).map((key) => ({
    key,
    limit: finiteNumber(split[key]),
    draw: splitDraw(key, readings),
  }));
}

/** Board draw: every GPU power draw reading plus each CPU package once. Null when none is numeric. */
export function boardDrawW(list: unknown): number | null {
  const readings = asObject(asObject(list).readings);
  let total = 0;
  let any = false;
  for (const [k, v] of Object.entries(readings)) {
    const n = finiteNumber(v);
    if (n === null) continue;
    if (/^nvml-gpu\/.+_power_draw_w$/.test(k) || /^cpu\/rapl\.package.*\.power_w$/.test(k)) {
      total += n;
      any = true;
    }
  }
  return any ? total : null;
}

export type FanRow = { key: string; pwm: string; owner: string };

export function fanRows(list: unknown): FanRow[] {
  const actuators = asObject(asObject(list).actuators);
  return Object.keys(actuators)
    .filter((key) => /fan/i.test(key))
    .map((key) => {
      const a = asObject(actuators[key]);
      const value = finiteNumber(a.value);
      return { key, pwm: value === null ? DASH : String(value), owner: text(a.owner) ?? DASH };
    });
}
export type Overview = {
  pluginsRunning: number;
  pluginsTotal: number;
  pluginsFaulted: number;
  budgetState: string;
  tripped: string | null;
  boardDraw: number | null;
  actuators: ActuatorRow[];
  splits: SplitRow[];
  fans: FanRow[];
};

export function overview(status: unknown, list: unknown): Overview {
  const s = asObject(status);
  const plugins = asObject(s.plugins);
  const names = Object.keys(plugins);
  const states = names.map((n) => asObject(plugins[n]).state);
  const tripped = s.tripped;
  const trippedEmpty =
    tripped === null ||
    tripped === undefined ||
    tripped === false ||
    (Array.isArray(tripped) && tripped.length === 0) ||
    (typeof tripped === "object" && tripped !== null && !Array.isArray(tripped) && Object.keys(tripped).length === 0);
  return {
    pluginsRunning: states.filter((st) => st === "running").length,
    pluginsTotal: names.length,
    pluginsFaulted: states.filter((st) => st === "faulted").length,
    budgetState: text(asObject(s.budget).state) ?? DASH,
    tripped: trippedEmpty ? null : "tripped",
    boardDraw: boardDrawW(list),
    actuators: actuatorRows(list, status),
    splits: splitRows(status, list),
    fans: fanRows(list),
  };
}

/** JSON with object keys sorted at every depth. Used for the write preview and the POST body. */
export function canonicalJson(value: unknown): string {
  return JSON.stringify(sortKeys(value));
}

function sortKeys(v: unknown): unknown {
  if (Array.isArray(v)) return v.map(sortKeys);
  if (typeof v === "object" && v !== null) {
    const out: Obj = {};
    for (const k of Object.keys(v).sort()) out[k] = sortKeys((v as Obj)[k]);
    return out;
  }
  return v;
}
