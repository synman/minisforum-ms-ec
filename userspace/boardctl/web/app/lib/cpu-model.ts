// CPU page view-model. Every accessor takes unknown input and never throws.
import { actuatorRows, asObject, CPU_PACKAGE_TEMP, cpuPackageDraws, finiteNumber, type ActuatorRow } from "./board-model";

export type CpuView = {
  packageC: number | null;
  hottestCoreC: number | null;
  cores: { label: string; c: number }[];
  packageW: number | null;
  pl1: number | null;
  pl2: number | null;
  freq: { policy: number; mhz: number; maxMhz: number | null }[];
  freqMaxMhz: number | null;
  throttle: { pkg: number | null; core: number | null };
  system: { label: string; c: number | null }[];
  limits: ActuatorRow[];
  mmio: ActuatorRow[];
  utilPct: number | null;
  load: { m1: number | null; m5: number | null; m15: number | null };
  cpus: number | null;
  coreUtil: { cpu: number; pct: number }[];
  memory: { usedGib: number | null; totalGib: number | null; usedPct: number | null };
};

// coretemp temp1 is the package sensor, so cores start at temp2.
const CORE = /^hwmon-ro\/coretemp\.coretemp\.0\.temp(\d+)$/;
const FREQ = /^cpu\/freq\.policy(\d+)\.cur_mhz$/;
const CORE_UTIL = /^cpu\/util\.cpu(\d+)_pct$/;

const SYSTEM: readonly [string, string][] = [
  ["EC CPU", "ec/temp_cpu"],
  ["EC board", "ec/temp_board"],
  ["EC sys2", "ec/temp_board2"],
  ["NVMe0", "hwmon-ro/nvme.nvme0.temp1"],
  ["NVMe1", "hwmon-ro/nvme.nvme1.temp1"],
  ["DIMM 0", "hwmon-ro/spd5118.0-0050.temp1"],
  ["DIMM 1", "hwmon-ro/spd5118.0-0051.temp1"],
  ["DIMM 2", "hwmon-ro/spd5118.0-0052.temp1"],
  ["DIMM 3", "hwmon-ro/spd5118.0-0053.temp1"],
  ["NIC", "hwmon-ro/r8169_0_af00:00.r8169-0-af00:00.temp1"],
];

export function cpuView(list: unknown, status: unknown): CpuView {
  const readings = asObject(asObject(list).readings);
  const actuators = asObject(asObject(list).actuators);
  const n = (k: string) => finiteNumber(readings[k]);

  const cores: { label: string; c: number }[] = [];
  const freq: CpuView["freq"] = [];
  const coreUtil: CpuView["coreUtil"] = [];
  for (const k of Object.keys(readings)) {
    const value = n(k);
    const core = CORE.exec(k);
    if (core && Number(core[1]) > 1 && value !== null) cores.push({ label: core[1], c: value });
    const f = FREQ.exec(k);
    if (f && value !== null) {
      const policy = Number(f[1]);
      freq.push({ policy, mhz: value, maxMhz: finiteNumber(asObject(actuators[`cpu-freq/policy${policy}_max_mhz`]).max) });
    }
    const util = CORE_UTIL.exec(k);
    if (util && value !== null) coreUtil.push({ cpu: Number(util[1]), pct: value });
  }
  cores.sort((a, b) => Number(a.label) - Number(b.label));
  freq.sort((a, b) => a.policy - b.policy);
  coreUtil.sort((a, b) => a.cpu - b.cpu);

  const pkgs = cpuPackageDraws(readings);
  const rows = actuatorRows(list, status);
  return {
    packageC: n(CPU_PACKAGE_TEMP),
    hottestCoreC: cores.length === 0 ? null : Math.max(...cores.map((x) => x.c)),
    cores,
    packageW: pkgs.length === 0 ? null : pkgs.reduce((a, b) => a + b, 0),
    pl1: n("cpu-power/pl1_w"),
    pl2: n("cpu-power/pl2_w"),
    freq,
    freqMaxMhz: freq.length === 0 ? null : Math.max(...freq.map((f) => f.mhz)),
    throttle: { pkg: n("cpu/throttle.package_count"), core: n("cpu/throttle.core_count") },
    system: SYSTEM.map(([label, key]) => ({ label, c: n(key) })),
    limits: rows.filter((a) => /^cpu-power\/pl[12]_w$/.test(a.key)),
    mmio: rows.filter((a) => /^cpu-power-mmio\/mmio_pl[124]_w$/.test(a.key)),
    utilPct: n("cpu/util.total_pct"),
    load: { m1: n("cpu/load.1m"), m5: n("cpu/load.5m"), m15: n("cpu/load.15m") },
    cpus: n("cpu/load.cpus"),
    coreUtil,
    memory: { usedGib: n("cpu/mem.used_gib"), totalGib: n("cpu/mem.total_gib"), usedPct: n("cpu/mem.used_pct") },
  };
}

const twoDp = (v: number | null): string => (v === null ? "—" : v.toFixed(2));

/** "load 1.21 · 0.98 · 0.80 of 24 CPUs"; the " of N CPUs" part is left out when the CPU count is unknown. */
export function loadCaption(v: CpuView): string {
  const avgs = [v.load.m1, v.load.m5, v.load.m15].map(twoDp).join(" · ");
  return `load ${avgs}${v.cpus === null ? "" : ` of ${v.cpus} CPUs`}`;
}
