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

const SPLIT_NAMES = new Map<string, string>([
  ["nvml-gpu/blackwell_power_limit_w", "Blackwell"],
  ["nvml-gpu/ada_power_limit_w", "Ada"],
  ["cpu-power/pl1_w", "CPU PL1"],
  ["cpu-power/pl2_w", "CPU PL2"],
]);

/** Limits that make up the board limit, by the budget rule in budget.py: Blackwell + Ada + PL2 <= budget_w. PL1 is never in the sum. */
export const BOARD_LIMIT_KEYS = ["nvml-gpu/blackwell_power_limit_w", "nvml-gpu/ada_power_limit_w", "cpu-power/pl2_w"];

/** The budget limit: Blackwell + Ada + PL2 limits, the rule in budget.py, or null when any is missing. */
export function budgetLimitSum(splits: SplitRow[]): number | null {
  return sumIfAll(BOARD_LIMIT_KEYS.map((k) => splits.find((r) => r.key === k)?.limit ?? null));
}

/** Display name for a budget split key. An unknown key shows itself. */
export function splitName(key: string): string {
  return SPLIT_NAMES.get(key) ?? key;
}

/** The sum when every part is numeric, else null: a partial sum is never shown as a whole one. */
export function sumIfAll(values: (number | null)[]): number | null {
  return values.every((n): n is number => n !== null) ? values.reduce((a, b) => a + b, 0) : null;
}

export function splitRows(status: unknown, list: unknown): SplitRow[] {
  const split = asObject(asObject(asObject(status).budget).split);
  const readings = asObject(asObject(list).readings);
  return Object.keys(split).map((key) => ({
    key,
    limit: finiteNumber(split[key]),
    draw: splitDraw(key, readings),
  }));
}

/** Board draw: the Blackwell and Ada draws plus each CPU package once. Null unless both GPU draws and at least one
 *  CPU package draw are numeric, so a partial sum is never shown as a whole one. */
export function boardDrawW(list: unknown): number | null {
  const readings = asObject(asObject(list).readings);
  const cpu = cpuPackageDraws(readings);
  if (cpu.length === 0) return null;
  const gpus = ["nvml-gpu/blackwell_power_draw_w", "nvml-gpu/ada_power_draw_w"].map((k) => finiteNumber(readings[k]));
  return sumIfAll([...gpus, cpu.reduce((a, b) => a + b, 0)]);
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
  { name: "CPU Fan", rpm: "ec/fan_cpu", pwm: "ec/pwm1", unit: "pwm" },
  { name: "SYS Fan 1", rpm: "ec/fan_sys1", pwm: "ec/pwm2", unit: "pwm" },
  { name: "SYS Fan 2", rpm: "ec/fan_sys2", pwm: "ec/pwm3", unit: "pwm" },
  { name: "B70", rpm: "xe-b70/fan_rpm", pwm: "xe-b70/fan", unit: "pwm255" },
  { name: "Blackwell", rpm: null, pwm: "nvml-fan/blackwell_fan", unit: "pct" },
  { name: "Ada", rpm: null, pwm: "nvml-fan/ada_fan", unit: "pct" },
] as const;

/** Curve input keys as the wireframe names them. An input outside this map shows its own key. */
export const INPUT_LABELS: Record<string, string> = {
  "ec/temp_cpu": "CPU",
  "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4": "CPU package",
  "nvml-fan/ada_temp": "Ada",
  "nvml-fan/blackwell_temp": "Blackwell",
};

export type FanRow = { name: string; rpm: string; pwm: string; drivenBy: string };

export function fanRows(list: unknown, status: unknown): FanRow[] {
  const readings = asObject(asObject(list).readings);
  const requests = asObject(asObject(status).requests);
  return FAN_ROWS.map((f) => ({
    name: f.name,
    rpm: f.rpm === null ? DASH : fmt(readings[f.rpm]),
    pwm: f.unit === "pct" ? pct(readings[f.pwm]) : f.unit === "pwm255" ? pwm255(readings[f.pwm]) : fmt(readings[f.pwm]),
    drivenBy: drivenBy(requests, status, f.pwm),
  }));
}

/** Who drives a duty: the policy curve's input, BIOS or firmware when nothing requests it, else the request kind. */
function drivenBy(requests: Obj, status: unknown, key: string): string {
  const kind = text(asObject(requests[key]).kind);
  if (kind === null) return key.startsWith("ec/") ? "BIOS" : "firmware";
  if (kind !== "policy") return kind;
  const policy = asObject(asObject(asObject(status).clients).policy);
  const table = asObject(asObject(policy.profiles)[text(policy.profile) ?? ""]);
  const input = text(asObject(table[key]).input);
  if (input === null) return "policy";
  const label = Object.prototype.hasOwnProperty.call(INPUT_LABELS, input) ? INPUT_LABELS[input] : input;
  return `policy: ${label} curve`;
}

function pct(v: unknown): string {
  const n = finiteNumber(v);
  return n === null ? DASH : `${n}%`;
}

/** A 0 to 255 PWM duty as a whole percent. */
function pwm255(v: unknown): string {
  const n = finiteNumber(v);
  return n === null ? DASH : `${Math.round((n * 100) / 255)}%`;
}

const B70_TEMP = /^hwmon-ro\/xe\.0000:89:00\.0\.temp/;
export const CPU_PACKAGE_TEMP = "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4";

export function fmt(v: unknown): string {
  const n = finiteNumber(v);
  return n === null ? DASH : String(n);
}

/** Thermals are the ids the plugins expose as temperatures. */
function readingOrNull(readings: Obj, key: string): number | null {
  return finiteNumber(readings[key]);
}

export type HottestGpu = { c: number; name: "Blackwell" | "Ada" | "B70" };

/** Hottest of Blackwell, Ada and B70. B70 is the max of its xe hwmon temperature readings. */
export function hottestGpu(list: unknown): HottestGpu | null {
  const readings = asObject(asObject(list).readings);
  const b70 = Object.entries(readings)
    .filter(([k]) => B70_TEMP.test(k))
    .map(([, v]) => finiteNumber(v))
    .filter((n): n is number => n !== null);
  const candidates: HottestGpu[] = [];
  const blackwell = readingOrNull(readings, "nvml-fan/blackwell_temp");
  if (blackwell !== null) candidates.push({ c: blackwell, name: "Blackwell" });
  const ada = readingOrNull(readings, "nvml-fan/ada_temp");
  if (ada !== null) candidates.push({ c: ada, name: "Ada" });
  if (b70.length > 0) candidates.push({ c: Math.max(...b70), name: "B70" });
  return candidates.length === 0 ? null : candidates.reduce((a, b) => (b.c > a.c ? b : a));
}

export type Overview = {
  pluginsRunning: number;
  pluginsTotal: number;
  pluginsFaulted: number;
  budgetState: string;
  commit: string | null;
  tickS: number | null;
  budgetW: number | null;
  drift: "configured" | "absent";
  tripped: string | null;
  boardDraw: number | null;
  cpuPackageC: number | null;
  hottestGpu: HottestGpu | null;
  policy: boolean;
  splitLimitSumW: number | null;
  ecoflowInputW: number | null;
  ecoflowBatteryPct: number | null;
  actuators: ActuatorRow[];
  splits: SplitRow[];
  fans: FanRow[];
};

export type StatusChips = {
  pluginsRunning: number;
  pluginsTotal: number;
  pluginsFaulted: number;
  budgetW: number | null;
  budgetState: string;
  policy: boolean;
  drift: "configured" | "absent";
  tripped: string | null;
  commit: string | null;
};

/** The status-bar chips every page shows, from the daemon status reply. */
export function statusChips(status: unknown): StatusChips {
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
    budgetW: finiteNumber(s.budget_w),
    budgetState: text(asObject(s.budget).state) ?? DASH,
    policy: Object.prototype.hasOwnProperty.call(asObject(s.clients), "policy"),
    drift: Object.prototype.hasOwnProperty.call(asObject(s.clients), "drift") ? "configured" : "absent",
    tripped: trippedEmpty ? null : "tripped",
    commit: text(s.commit),
  };
}

export function overview(status: unknown, list: unknown): Overview {
  const s = asObject(status);
  const splits = splitRows(status, list);
  const readings = asObject(asObject(list).readings);
  return {
    ...statusChips(status),
    tickS: finiteNumber(s.tick_s),
    boardDraw: boardDrawW(list),
    cpuPackageC: readingOrNull(readings, CPU_PACKAGE_TEMP),
    hottestGpu: hottestGpu(list),
    splitLimitSumW: budgetLimitSum(splits),
    ecoflowInputW: readingOrNull(readings, "ecoflow/input_watts"),
    ecoflowBatteryPct: readingOrNull(readings, "ecoflow/soc_percent"),
    actuators: actuatorRows(list, status),
    splits,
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
