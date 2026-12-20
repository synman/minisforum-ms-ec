import { describe, expect, it } from "vitest";
import { gpuViews, vramGib } from "@/lib/gpu-model";
import { fmtGib } from "@/lib/format";
import { cpuView, loadCaption } from "@/lib/cpu-model";
import { ecoflowView } from "@/lib/ecoflow-model";
import { SNAP_LIST, SNAP_STATUS } from "./fixtures/snap";

const views = gpuViews(SNAP_LIST, SNAP_STATUS);
const [bw, ada, b70] = views;

describe("device models on the live snapshot", () => {
  it("gpuViews on the live snapshot: Blackwell", () => {
    expect(bw.clock).toMatchObject({ mhz: 360, maxMhz: 3090 });
    expect(bw.memClockMhz).toBe(405);
    expect(bw.power).toEqual({ draw: 8.837, limit: 110, limitLabel: "limit" });
    expect(bw.temps).toEqual([{ label: "GPU", c: 31 }]);
    expect(bw.fan.speedText).toBe("30%");
    expect(bw.utilPct).toBe(0);
    expect(bw.offsets.find((o) => o.label === "gfx")?.value).toBe(180);
    expect(bw.offsets.find((o) => o.label === "mem")?.value).toBe(4198);
    expect(bw.differ).toBe("P0=P2");
    expect(bw.statesCovered).toBe(2);
    expect(bw.oc.vf.length).toBe(0);
  });

  it("gpuViews: Ada", () => {
    expect(ada.clock).toMatchObject({ mhz: 210, maxMhz: 3105 });
    expect(ada.power).toEqual({ draw: 6.072, limit: 80, limitLabel: "limit" });
    expect(ada.temps).toEqual([{ label: "GPU", c: 44 }]);
    expect(ada.fan.speedText).toBe("38%");
    expect(ada.offsets.map((o) => o.value)).toEqual([200, 3000]);
    expect(ada.vbios).toContainEqual({ key: "nvbios/ada_vbios_image", value: "10" });
    expect(ada.vbios).toContainEqual({ key: "nvbios/ada.loaded_index", value: "10" });
  });

  it("gpuViews: B70", () => {
    expect(b70.clock.mhz).toBe(0);
    expect(b70.clock.maxMhz).toBe(2800);
    expect(b70.clock.markers).toEqual([
      { at: 400, label: "min 400 MHz" },
      { at: 2800, label: "requested 2,800 MHz" },
    ]);
    expect(b70.power).toEqual({ draw: null, limit: 275, limitLabel: "cap" });
    expect(b70.temps).toEqual([{ label: "pkg", c: 28 }, { label: "VRAM", c: 30 }]);
    expect(b70.fan.speedText).toBe("1,035 rpm");
    expect(b70.fan.speedPct).toBe(20);
    expect(b70.utilNote).toBe("idle");
    expect(b70.actuators.length).toBe(6);
    expect(b70.oc.scalars.length).toBe(2);
    expect(b70.oc.vf.length).toBe(86);
    expect(b70.oc.vf[0].key).toBe("xe-b70-oc/vf0_mv");
    expect(b70.oc.vf[10].key).toBe("xe-b70-oc/vf10_mv");
    expect(b70.oc.vf[85].key).toBe("xe-b70-oc/vf85_mv");
    expect(b70.ocAppliedMhz).toBe(2625);
  });

  it("gpuViews: the applied B70 VRAM clock is read by pattern, whatever the card slot address", () => {
    const rest: Record<string, unknown> = { ...SNAP_LIST.readings };
    delete rest["hwmon-ro/xe_oc.0000:89:00.0.freq1"];
    const b70Applied = (readings: Record<string, unknown>) => gpuViews({ ...SNAP_LIST, readings }, SNAP_STATUS)[2].ocAppliedMhz;
    expect(b70Applied({ ...rest, "hwmon-ro/xe_oc.0000:8a:00.0.freq1": 2700 })).toBe(2700);
    expect(b70Applied(rest)).toBeNull();
    expect(gpuViews({ ...SNAP_LIST, readings: rest }, SNAP_STATUS)[0].ocAppliedMhz).toBeNull();
  });

  it("gpuViews tolerates null, [], and {}", () => {
    for (const input of [null, [], {}]) {
      const v = gpuViews(input, input);
      expect(v).toHaveLength(3);
      for (const g of v) {
        expect(g.clock.mhz).toBeNull();
        expect(g.clock.maxMhz).toBeNull();
        expect(g.power.draw).toBeNull();
        expect(g.power.limit).toBeNull();
        expect(g.utilPct).toBeNull();
      }
    }
  });

  it("cpuView on the live snapshot", () => {
    const c = cpuView(SNAP_LIST, SNAP_STATUS);
    expect(c.packageC).toBe(44);
    expect(c.hottestCoreC).toBe(44);
    expect(c.cores).toHaveLength(24);
    expect(c.packageW).toBeCloseTo(19.62, 2);
    expect(c.pl1).toBe(100);
    expect(c.pl2).toBe(170);
    expect(c.freq).toHaveLength(24);
    expect(c.freq.map((f) => f.policy)).toEqual(Array.from({ length: 24 }, (_, i) => i));
    expect(c.freq[0].maxMhz).toBe(5500);
    expect(c.freq[10].maxMhz).toBe(4700);
    expect(c.freq[2].maxMhz).toBeNull();
    expect(c.freqMaxMhz).toBeCloseTo(4843.182, 2);
    expect(c.throttle).toEqual({ pkg: 125, core: 306 });
    expect(c.limits).toHaveLength(2);
    expect(c.mmio).toHaveLength(3);
  });

  it("ecoflowView on the live snapshot", () => {
    const e = ecoflowView(SNAP_LIST, SNAP_STATUS);
    expect(e.soc).toBe(98);
    expect(e.inputW).toBe(59);
    expect(e.outputW).toBe(59);
    expect(e.acInW).toBe(67);
    expect(e.solarInW).toBe(0);
    expect(e.reserve).toBe(60);
    expect(e.minDischarge).toBe(15);
    expect(e.maxCharge).toBe(100);
    expect(e.dischargeMin).toBe(5939);
    expect(e.groups.map((g) => g.title)).toEqual(["Charge limits", "Timeouts", "Switches"]);
    expect(e.groups.map((g) => g.rows.length)).toEqual([5, 4, 9]);
    expect(e.flags.find((f) => f.label === "X-Boost")?.on).toBe(true);
    expect(e.flags.find((f) => f.label === "DC output")?.on).toBe(false);
  });
});

describe("device model branches the snapshot does not reach", () => {
  it("gpuViews: B70 reads busy when the busy flag is 1", () => {
    const list = { ...SNAP_LIST, readings: { ...SNAP_LIST.readings, "xe-b70-power/busy": 1 } };
    expect(gpuViews(list, SNAP_STATUS)[2].utilNote).toBe("busy");
  });

  it("gpuViews: a vbios reading under the GPU's own nvml prefix is listed", () => {
    const list = { ...SNAP_LIST, readings: { ...SNAP_LIST.readings, "nvml-gpu/ada_vbios_rev": 7 } };
    expect(gpuViews(list, SNAP_STATUS)[1].vbios).toContainEqual({ key: "nvml-gpu/ada_vbios_rev", value: "7" });
  });

  it("ecoflowView: an unmatched actuator lands in Other", () => {
    const actuators = { ...SNAP_LIST.actuators, "ecoflow/mystery_level": { min: 0, max: 100, unit: "", value: 5, floor: 0 } };
    const e = ecoflowView({ ...SNAP_LIST, actuators }, SNAP_STATUS);
    expect(e.groups.map((g) => g.title)).toEqual(["Charge limits", "Timeouts", "Switches", "Other"]);
    expect(e.groups[3].rows.map((r) => r.key)).toEqual(["ecoflow/mystery_level"]);
  });

  it("ecoflowView: a flag whose reading is missing is not shown", () => {
    const readings = { ...SNAP_LIST.readings };
    delete (readings as Record<string, unknown>)["ecoflow/xboost"];
    const e = ecoflowView({ ...SNAP_LIST, readings }, SNAP_STATUS);
    expect(e.flags.map((f) => f.label)).not.toContain("X-Boost");
  });
});

describe("B70 overclock order", () => {
  it("gpuViews: vf rows are sorted by number whatever order the list keeps them in", () => {
    const actuators = Object.fromEntries(Object.entries(SNAP_LIST.actuators).reverse());
    const vf = gpuViews({ ...SNAP_LIST, actuators }, SNAP_STATUS)[2].oc.vf;
    expect(vf[0].key).toBe("xe-b70-oc/vf0_mv");
    expect(vf[10].key).toBe("xe-b70-oc/vf10_mv");
    expect(vf[85].key).toBe("xe-b70-oc/vf85_mv");
  });
});

describe("GPU cards keep their own fan when the config hides it", () => {
  it("gpuViews does not throw and keeps each card's fan with every GPU fan hidden", () => {
    const status = { ...(SNAP_STATUS as object), clients: { ui: { hide_fans: ["nvml-fan/blackwell_fan", "nvml-fan/ada_fan", "xe-b70/fan"] } } };
    const cards = gpuViews(SNAP_LIST, status);
    expect(cards.map((c) => c.fan.dutyKey)).toEqual(["nvml-fan/blackwell_fan", "nvml-fan/ada_fan", "xe-b70/fan"]);
  });
});

describe("CPU load readings", () => {
  const LOAD_LIST = {
    readings: {
      "cpu/util.total_pct": 37.4,
      "cpu/load.1m": 1.21, "cpu/load.5m": 0.98, "cpu/load.15m": 0.8, "cpu/load.cpus": 24,
      "cpu/util.cpu10_pct": 12, "cpu/util.cpu2_pct": 50, "cpu/util.cpu3_pct": null,
    },
    actuators: {},
  };

  it("cpuView reads utilPct, load, cpus and coreUtil, sorted by cpu number with a null skipped", () => {
    const c = cpuView(LOAD_LIST, {});
    expect(c.utilPct).toBe(37.4);
    expect(c.load).toEqual({ m1: 1.21, m5: 0.98, m15: 0.8 });
    expect(c.cpus).toBe(24);
    expect(c.coreUtil).toEqual([{ cpu: 2, pct: 50 }, { cpu: 10, pct: 12 }]);
  });

  it("cpuView: the load fields are null and coreUtil is empty when the keys are absent", () => {
    const c = cpuView({ readings: {}, actuators: {} }, {});
    expect(c.utilPct).toBeNull();
    expect(c.load).toEqual({ m1: null, m5: null, m15: null });
    expect(c.cpus).toBeNull();
    expect(c.coreUtil).toEqual([]);
  });

  it("loadCaption: two decimals, a dash for a missing average, and the CPU count when known", () => {
    expect(loadCaption(cpuView(LOAD_LIST, {}))).toBe("load 1.21 · 0.98 · 0.80 of 24 CPUs");
    const partial = cpuView({ readings: { "cpu/load.1m": 1.2, "cpu/load.5m": null }, actuators: {} }, {});
    expect(loadCaption(partial)).toBe("load 1.20 · — · —");
    const noCount = cpuView({ readings: { "cpu/load.1m": 1.2, "cpu/load.5m": 0.5, "cpu/load.15m": 0.25 }, actuators: {} }, {});
    expect(loadCaption(noCount)).toBe("load 1.20 · 0.50 · 0.25");
  });
});

describe("memory and VRAM readings", () => {
  it("cpuView reads host memory used, total and percent, and nulls when missing", () => {
    const v = cpuView({ readings: { "cpu/mem.used_gib": 100.4, "cpu/mem.total_gib": 125, "cpu/mem.used_pct": 80.3 }, actuators: {} }, {});
    expect(v.memory).toEqual({ usedGib: 100.4, totalGib: 125, usedPct: 80.3 });
    expect(cpuView({ readings: {}, actuators: {} }, {}).memory).toEqual({ usedGib: null, totalGib: null, usedPct: null });
  });

  it("gpuViews gives each card its VRAM in GiB from the MiB readings", () => {
    const list = {
      readings: {
        "nvml-gpu/blackwell_vram_used_mib": 22095, "nvml-gpu/blackwell_vram_total_mib": 24467,
        "nvml-gpu/ada_vram_used_mib": 10240, "nvml-gpu/ada_vram_total_mib": 20480,
        "xe-b70/vram_used_mib": 16328, "xe-b70/vram_total_mib": 32656,
      },
      actuators: {},
    };
    const [bw, ada, b70] = gpuViews(list, {});
    expect(fmtGib(bw.vram.usedGib, bw.vram.totalGib)).toBe("21.6 of 23.9 GiB");
    expect(ada.vram).toEqual({ usedGib: 10, totalGib: 20 });
    expect(b70.vram).toEqual({ usedGib: 15.9453125, totalGib: 31.890625 });
  });

  it("VRAM is null on both sides when either reading is missing or the total is not positive", () => {
    expect(vramGib({ "a": 5 }, "a", "b")).toEqual({ usedGib: null, totalGib: null });
    expect(vramGib({ "a": 5, "b": 0 }, "a", "b")).toEqual({ usedGib: null, totalGib: null });
    expect(vramGib(null, "a", "b")).toEqual({ usedGib: null, totalGib: null });
    expect(fmtGib(null, 4)).toBe("—");
  });
});
