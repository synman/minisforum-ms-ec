import type { HistoryRow } from "@/components/kit/useHistory";
import { ENTITY, COLOR } from "@/lib/tokens";
import { FAN_ROWS } from "@/lib/board-model";

export type SeriesSpec = { key: string; label: string; color: string; scale?: (v: number) => number };
export type Group = { title: string; unit: string; yMin?: number; yMax?: number; series: SeriesSpec[] };

/** EC duty is a 0 to 255 register; the chart shows percent. */
const pwm = (v: number) => Math.round((v * 100) / 255);

export const GROUPS: Group[] = [
  {
    title: "Temperatures °C", unit: " °C", yMin: 20, yMax: 100,
    series: [
      { label: "CPU pkg", key: "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4", color: ENTITY.cpu },
      { label: "Blackwell", key: "nvml-fan/blackwell_temp", color: ENTITY.blackwell },
      { label: "Ada", key: "nvml-fan/ada_temp", color: ENTITY.ada },
      { label: "B70", key: "xe-b70/temp_pkg", color: ENTITY.b70 },
      { label: "NVMe0", key: "hwmon-ro/nvme.nvme0.temp1", color: ENTITY.nvme },
      { label: "EC sys2", key: "ec/temp_board2", color: ENTITY.board },
    ],
  },
  {
    title: "Power W", unit: " W", yMin: 0,
    series: [
      { label: "Blackwell", key: "nvml-gpu/blackwell_power_draw_w", color: ENTITY.blackwell },
      { label: "Ada", key: "nvml-gpu/ada_power_draw_w", color: ENTITY.ada },
      { label: "CPU package", key: "cpu/rapl.package-0.power_w", color: ENTITY.cpu },
      { label: "B70", key: "xe-b70-power/power_draw_w", color: ENTITY.b70 },
    ],
  },
  {
    title: "Fan speed rpm", unit: " rpm", yMin: 0,
    series: [
      { label: "CPU Fan", key: "ec/fan_cpu", color: ENTITY.cpu },
      { label: "SYS Fan 1", key: "ec/fan_sys1", color: ENTITY.sys1 },
      { label: "SYS Fan 2", key: "ec/fan_sys2", color: ENTITY.sys2 },
      { label: "B70", key: "xe-b70/fan_rpm", color: ENTITY.b70 },
      { label: "Blackwell", key: "nvml-fan/blackwell_fan_rpm", color: ENTITY.blackwell },
      { label: "Ada", key: "nvml-fan/ada_fan_rpm", color: ENTITY.ada },
    ],
  },
  {
    title: "Fan duty %", unit: "%", yMin: 0, yMax: 100,
    series: [
      { label: "CPU Fan", key: "ec/pwm1", color: ENTITY.cpu, scale: pwm },
      { label: "SYS Fan 1", key: "ec/pwm2", color: ENTITY.sys1, scale: pwm },
      { label: "SYS Fan 2", key: "ec/pwm3", color: ENTITY.sys2, scale: pwm },
      { label: "PCIE", key: "ec/pwm4", color: ENTITY.pcie, scale: pwm },
      { label: "B70", key: "xe-b70/fan", color: ENTITY.b70, scale: pwm },
      { label: "Blackwell", key: "nvml-fan/blackwell_fan", color: ENTITY.blackwell },
      { label: "Ada", key: "nvml-fan/ada_fan", color: ENTITY.ada },
    ],
  },
  {
    title: "GPU clocks MHz", unit: " MHz", yMin: 0,
    series: [
      { label: "Blackwell", key: "nvml-gpu/blackwell_gfx_clock_mhz", color: ENTITY.blackwell },
      { label: "Ada", key: "nvml-gpu/ada_gfx_clock_mhz", color: ENTITY.ada },
      { label: "B70", key: "xe-b70-power/gt_act_mhz", color: ENTITY.b70 },
    ],
  },
  {
    title: "EcoFlow W", unit: " W", yMin: 0,
    series: [
      { label: "Input", key: "ecoflow/input_watts", color: COLOR.cyan },
      { label: "Output", key: "ecoflow/output_watts", color: COLOR.violet },
    ],
  },
  {
    title: "EcoFlow battery %", unit: "%", yMin: 0, yMax: 100,
    series: [{ label: "Battery", key: "ecoflow/soc_percent", color: ENTITY.ecoflow }],
  },
];

/** GROUPS without the series of hidden fans: a hidden duty key drops its duty series and its rpm series. A group left
 *  with no series is dropped. */
export function visibleGroups(groups: Group[], hidden: Set<string>): Group[] {
  const dropped = new Set<string>(hidden);
  for (const f of FAN_ROWS) if (hidden.has(f.pwm) && f.rpm !== null) dropped.add(f.rpm);
  return groups
    .map((g) => ({ ...g, series: g.series.filter((s) => !dropped.has(s.key)) }))
    .filter((g) => g.series.length > 0);
}

/** Every series key of GROUPS, in page order. */
export const HISTORY_KEYS: string[] = GROUPS.flatMap((g) => g.series.map((s) => s.key));

export const WINDOWS: { label: string; seconds: number }[] = [
  { label: "15 m", seconds: 900 },
  { label: "1 h", seconds: 3600 },
  { label: "6 h", seconds: 21600 },
  { label: "12 h", seconds: 43200 },
];

/** Buckets of consecutive rows, each averaged per key; a key with no finite value in a bucket is absent. */
export function downsample(rows: HistoryRow[], maxPoints: number): HistoryRow[] {
  if (rows.length <= maxPoints) return rows;
  const size = Math.ceil(rows.length / maxPoints);
  const out: HistoryRow[] = [];
  for (let i = 0; i < rows.length; i += size) {
    const bucket = rows.slice(i, i + size);
    const sums = new Map<string, { sum: number; n: number }>();
    for (const row of bucket) {
      for (const [k, v] of Object.entries(row.r)) {
        if (typeof v !== "number" || !Number.isFinite(v)) continue;
        const acc = sums.get(k) ?? { sum: 0, n: 0 };
        acc.sum += v;
        acc.n += 1;
        sums.set(k, acc);
      }
    }
    out.push({ t: bucket[bucket.length - 1].t, r: Object.fromEntries([...sums].map(([k, a]) => [k, a.sum / a.n])) });
  }
  return out;
}
