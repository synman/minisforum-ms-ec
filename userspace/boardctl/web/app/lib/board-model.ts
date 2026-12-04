// Pure view-model over the daemon's status and list replies. Every accessor tolerates missing
// fields, nulls, empty dicts and wrong types; nothing here throws. Ids are the real plugin ids
// (userspace/boardctl/plugins/*/__init__.py): reading keys are "<plugin>/<id>".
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

const GPU_POWER_DRAW = /^nvml-gpu\/(blackwell|ada)_power_draw_w$/;
const CPU_PACKAGE_POWER = /^cpu\/rapl\.package.*\.power_w$/;

/** Draw for a budget split key. nvml-gpu/<card>_power_limit_w reads that card's draw; cpu-power/pl1_w
 *  and cpu-power/pl2_w read the sum of the RAPL package draws. Anything else is unknown (—). */
export function splitDraw(key: string, readings: Obj): number | null {
  const gpu = /^nvml-gpu\/(blackwell|ada)_power_limit_w$/.exec(key);
  if (gpu) return finiteNumber(readings[`nvml-gpu/${gpu[1]}_power_draw_w`]);
  if (/^cpu-power\/pl[12]_w$/.test(key)) {
    const packages = cpuPackageDraws(readings);
    return packages.length === 0 ? null : packages.reduce((a, b) => a + b, 0);
  }
  return null;
}

export function cpuPackageDraws(readings: Obj): number[] {
  const out: number[] = [];
  for (const [k, v] of Object.entries(readings)) {
    const n = finiteNumber(v);
    if (n !== null && CPU_PACKAGE_POWER.test(k)) out.push(n);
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

/** Board draw: every GPU power draw plus each CPU package once. Null when none is numeric. */
export function boardDrawW(list: unknown): number | null {
  const readings = asObject(asObject(list).readings);
  let total = 0;
  let any = false;
  for (const [k, v] of Object.entries(readings)) {
    const n = finiteNumber(v);
    if (n === null) continue;
    if (GPU_POWER_DRAW.test(k) || CPU_PACKAGE_POWER.test(k)) {
      total += n;
      any = true;
    }
  }
  return any ? total : null;
}

/** Source is the request kind that drives the actuator, or — when nothing requests it. */
function sourceOf(requests: Obj, key: string): string {
  return text(asObject(requests[key]).kind) ?? DASH;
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
      source: sourceOf(requests, key),
      min: finiteNumber(a.min),
      max: finiteNumber(a.max),
      floor: finiteNumber(a.floor),
      unit: text(a.unit) ?? "",
      value,
    };
  });
}

// Fan rows pair each RPM reading with the PWM it is driven by. ec pwm1..pwm3 are CPU, SYS 1 and
// SYS 2 (ec/__init__.py docstring); xe-b70 exposes its own fan reading and PWM.
export const FAN_ROWS = [
  { name: "CPU Fan", rpm: "ec/fan_cpu", pwm: "ec/pwm1" },
  { name: "SYS Fan 1", rpm: "ec/fan_sys1", pwm: "ec/pwm2" },
  { name: "SYS Fan 2", rpm: "ec/fan_sys2", pwm: "ec/pwm3" },
  { name: "B70", rpm: "xe-b70/fan_rpm", pwm: "xe-b70/fan" },
] as const;

export type FanRow = { name: string; rpm: string; pwm: string; drivenBy: string };

export function fanRows(list: unknown, status: unknown): FanRow[] {
  const readings = asObject(asObject(list).readings);
  const requests = asObject(asObject(status).requests);
  return FAN_ROWS.map((f) => ({
    name: f.name,
    rpm: fmt(readings[f.rpm]),
    pwm: fmt(readings[f.pwm]),
    drivenBy: sourceOf(requests, f.pwm),
  }));
}

const HOTTEST_GPU_TEMPS = ["nvml-fan/blackwell_temp", "nvml-fan/ada_temp", "xe-b70/temp_pkg", "xe-b70/temp_vram"];

export function fmt(v: unknown): string {
  const n = finiteNumber(v);
  return n === null ? DASH : String(n);
}

/** Thermals are the ids the plugins expose as temperatures. */
function readingOrNull(readings: Obj, key: string): number | null {
  return finiteNumber(readings[key]);
}

export function hottestGpuC(list: unknown): number | null {
  const readings = asObject(asObject(list).readings);
  const temps = HOTTEST_GPU_TEMPS.map((k) => readingOrNull(readings, k)).filter((n): n is number => n !== null);
  return temps.length === 0 ? null : Math.max(...temps);
}

export type Overview = {
  pluginsRunning: number;
  pluginsTotal: number;
  pluginsFaulted: number;
  budgetState: string;
  tripped: string | null;
  boardDraw: number | null;
  cpuPackageC: number | null;
  hottestGpuC: number | null;
  ecoflowInputW: number | null;
  ecoflowBatteryPct: number | null;
  actuators: ActuatorRow[];
  splits: SplitRow[];
  fans: FanRow[];
};

export function overview(status: unknown, list: unknown): Overview {
  const s = asObject(status);
  const readings = asObject(asObject(list).readings);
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
    cpuPackageC: readingOrNull(readings, "ec/temp_cpu"),
    hottestGpuC: hottestGpuC(list),
    ecoflowInputW: readingOrNull(readings, "ecoflow/input_watts"),
    ecoflowBatteryPct: readingOrNull(readings, "ecoflow/soc_percent"),
    actuators: actuatorRows(list, status),
    splits: splitRows(status, list),
    fans: fanRows(list, status),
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
