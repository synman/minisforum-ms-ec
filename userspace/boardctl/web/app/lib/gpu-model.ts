// GPU cards (Blackwell, Ada, B70) as one view-model. Every accessor takes unknown input and never throws.
import { actuatorRows, asObject, finiteNumber, fmt, text, type ActuatorRow } from "./board-model";
import { fanViews, type FanView } from "./fan-model";
import { differText } from "./pages-model";
import { fmtMhz } from "./format";
import { ENTITY } from "./tokens";

type Obj = Record<string, unknown>;

export type GpuView = {
  id: "blackwell" | "ada" | "b70";
  name: "Blackwell" | "Ada" | "B70";
  color: string;
  temps: { label: string; c: number | null }[];
  clock: { label: string; mhz: number | null; maxMhz: number | null; markers: { at: number; label: string }[] };
  memClockMhz: number | null;
  /** VRAM in use and in total, in GiB (the plugins read MiB). */
  vram: { usedGib: number | null; totalGib: number | null };
  power: { draw: number | null; limit: number | null; limitLabel: "limit" | "cap" };
  fan: FanView;
  utilPct: number | null;
  utilNote: string;
  offsets: { label: string; value: number | null; unit: string }[];
  differ: string | null;
  statesCovered: number | null;
  vbios: { key: string; value: string }[];
  actuators: ActuatorRow[];
  oc: { scalars: ActuatorRow[]; vf: ActuatorRow[] };
  ocAppliedMhz: number | null;
};

const VF = /^xe-b70-oc\/vf(\d+)_mv$/;
const OC_APPLIED = /^hwmon-ro\/xe_oc\..+\.freq1$/;

/** The applied B70 VRAM overclock. The card slot address in the key may change, so match the pattern. */
function ocAppliedOf(readings: Obj): number | null {
  const key = Object.keys(readings).find((k) => OC_APPLIED.test(k));
  return key === undefined ? null : finiteNumber(readings[key]);
}

const gib = (mib: number | null): number | null => (mib === null ? null : mib / 1024);

/** Both sides or neither: a used value with no total has no scale to show against. */
function vramOf(usedMib: number | null, totalMib: number | null): GpuView["vram"] {
  if (usedMib === null || totalMib === null || totalMib <= 0) return { usedGib: null, totalGib: null };
  return { usedGib: gib(usedMib), totalGib: gib(totalMib) };
}

/** A card's VRAM in GiB from its two MiB reading keys; never throws. */
export function vramGib(readings: unknown, usedKey: string, totalKey: string): GpuView["vram"] {
  const r = asObject(readings);
  return vramOf(finiteNumber(r[usedKey]), finiteNumber(r[totalKey]));
}

function fanOf(fans: FanView[], dutyKey: string): FanView {
  const fan = fans.find((f) => f.dutyKey === dutyKey);
  if (!fan) throw new Error(`no fan view for ${dutyKey}`);
  return fan;
}

function vbiosOf(readings: Obj, c: string): { key: string; value: string }[] {
  return Object.keys(readings)
    .filter((k) => k.startsWith(`nvbios/${c}.`) || k === `nvbios/${c}_vbios_image`
      || ((k.startsWith(`nvml-gpu/${c}_`) || k.startsWith(`nvml-fan/${c}_`)) && /vbios/i.test(k)))
    .sort()
    .map((k) => ({ key: k, value: fmt(readings[k]) }));
}

function nvidia(
  c: "blackwell" | "ada", name: "Blackwell" | "Ada", utilKey: string,
  readings: Obj, rows: ActuatorRow[], fans: FanView[],
): GpuView {
  const n = (k: string) => finiteNumber(readings[k]);
  const prefixes = [`nvml-gpu/${c}_`, `nvml-fan/${c}_`, `nvbios/${c}_`];
  return {
    id: c, name, color: ENTITY[c],
    temps: [{ label: "GPU", c: n(`nvml-fan/${c}_temp`) }],
    clock: { label: "gfx clock", mhz: n(`nvml-gpu/${c}_gfx_clock_mhz`), maxMhz: n(`nvml-gpu/${c}_locked_gfx_max_mhz`), markers: [] },
    memClockMhz: n(`nvml-gpu/${c}_mem_clock_mhz`),
    vram: vramOf(n(`nvml-gpu/${c}_vram_used_mib`), n(`nvml-gpu/${c}_vram_total_mib`)),
    power: { draw: n(`nvml-gpu/${c}_power_draw_w`), limit: n(`nvml-gpu/${c}_power_limit_w`), limitLabel: "limit" },
    fan: fanOf(fans, `nvml-fan/${c}_fan`),
    utilPct: n(utilKey),
    utilNote: "utilization",
    offsets: [
      { label: "gfx", value: n(`nvml-gpu/${c}_gfx_offset_mhz`), unit: " MHz" },
      { label: "mem", value: n(`nvml-gpu/${c}_mem_offset_mhz`), unit: " MHz" },
    ],
    differ: differText(readings[`nvml-gpu/${c}_offset_states_differ`]),
    statesCovered: n(`nvml-gpu/${c}_offset_states_covered`),
    vbios: vbiosOf(readings, c),
    actuators: rows.filter((a) => prefixes.some((p) => a.key.startsWith(p))),
    oc: { scalars: [], vf: [] },
    ocAppliedMhz: null,
  };
}

function b70(readings: Obj, rows: ActuatorRow[], fans: FanView[]): GpuView {
  const n = (k: string) => finiteNumber(readings[k]);
  const markers: { at: number; label: string }[] = [];
  const minMhz = n("xe-b70-power/gt_min_mhz");
  const curMhz = n("xe-b70-power/gt_cur_mhz");
  if (minMhz !== null) markers.push({ at: minMhz, label: `min ${fmtMhz(minMhz)}` });
  if (curMhz !== null) markers.push({ at: curMhz, label: `requested ${fmtMhz(curMhz)}` });
  const ocRows = rows.filter((a) => a.key.startsWith("xe-b70-oc/"));
  const vf = ocRows
    .filter((a) => VF.test(a.key))
    .sort((a, b) => Number(VF.exec(a.key)?.[1]) - Number(VF.exec(b.key)?.[1]));
  return {
    id: "b70", name: "B70", color: ENTITY.b70,
    temps: [{ label: "pkg", c: n("xe-b70/temp_pkg") }, { label: "VRAM", c: n("xe-b70/temp_vram") }],
    clock: { label: "gt clock", mhz: n("xe-b70-power/gt_act_mhz"), maxMhz: n("xe-b70-power/gt_max_mhz"), markers },
    memClockMhz: null,
    vram: vramOf(n("xe-b70/vram_used_mib"), n("xe-b70/vram_total_mib")),
    power: { draw: n("xe-b70-power/power_draw_w"), limit: n("xe-b70-power/power_cap_w"), limitLabel: "cap" },
    fan: fanOf(fans, "xe-b70/fan"),
    utilPct: n("xe-b70-power/busy_pct"),
    utilNote: n("xe-b70-power/busy") === 1 ? "busy" : "idle",
    offsets: [],
    differ: null,
    statesCovered: null,
    vbios: [],
    actuators: rows.filter((a) => a.key.startsWith("xe-b70/") || a.key.startsWith("xe-b70-power/")),
    oc: { scalars: ocRows.filter((a) => !VF.test(a.key)), vf },
    ocAppliedMhz: ocAppliedOf(readings),
  };
}

/** Blackwell, Ada and B70, in that order. */
export function gpuViews(list: unknown, status: unknown): GpuView[] {
  const readings = asObject(asObject(list).readings);
  const rows = actuatorRows(list, status);
  const fans = fanViews(list, status, true);
  return [
    nvidia("blackwell", "Blackwell", "powerwatch/powerwatch.bw_util", readings, rows, fans),
    nvidia("ada", "Ada", "powerwatch/powerwatch.ada_util", readings, rows, fans),
    b70(readings, rows, fans),
  ];
}
