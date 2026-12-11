import { describe, expect, it } from "vitest";
import { GROUPS, HISTORY_KEYS, downsample, visibleGroups } from "@/lib/history-model";
import { isNoopWrite, journalKind, perMinute } from "@/lib/journal-model";

describe("history model", () => {
  it("HISTORY_KEYS has 29 unique keys and at most 32", () => {
    expect(HISTORY_KEYS).toHaveLength(29);
    expect(new Set(HISTORY_KEYS).size).toBe(29);
    expect(HISTORY_KEYS.length).toBeLessThanOrEqual(32);
    expect(HISTORY_KEYS[0]).toBe("hwmon-ro/thermal.x86_pkg_temp.thermal_zone4");
    expect(HISTORY_KEYS).toContain("ec/pwm4");
    expect(HISTORY_KEYS).toContain("ecoflow/soc_percent");
  });

  it("GROUPS titles are in page order", () => {
    expect(GROUPS.map((g) => g.title)).toEqual(["Temperatures °C", "Power W", "Fan speed rpm", "Fan duty %", "GPU clocks MHz", "EcoFlow W", "EcoFlow battery %"]);
  });

  it("every group pins its unit, bounds and exact series keys", () => {
    const shape = GROUPS.map((g) => ({ title: g.title, unit: g.unit, yMin: g.yMin, yMax: g.yMax, keys: g.series.map((s) => s.key) }));
    expect(shape).toEqual([
      { title: "Temperatures °C", unit: " °C", yMin: 20, yMax: 100, keys: ["hwmon-ro/thermal.x86_pkg_temp.thermal_zone4", "nvml-fan/blackwell_temp", "nvml-fan/ada_temp", "xe-b70/temp_pkg", "hwmon-ro/nvme.nvme0.temp1", "ec/temp_board2"] },
      { title: "Power W", unit: " W", yMin: 0, yMax: undefined, keys: ["nvml-gpu/blackwell_power_draw_w", "nvml-gpu/ada_power_draw_w", "cpu/rapl.package-0.power_w", "xe-b70-power/power_draw_w"] },
      { title: "Fan speed rpm", unit: " rpm", yMin: 0, yMax: undefined, keys: ["ec/fan_cpu", "ec/fan_sys1", "ec/fan_sys2", "xe-b70/fan_rpm", "nvml-fan/blackwell_fan_rpm", "nvml-fan/ada_fan_rpm"] },
      { title: "Fan duty %", unit: "%", yMin: 0, yMax: 100, keys: ["ec/pwm1", "ec/pwm2", "ec/pwm3", "ec/pwm4", "xe-b70/fan", "nvml-fan/blackwell_fan", "nvml-fan/ada_fan"] },
      { title: "GPU clocks MHz", unit: " MHz", yMin: 0, yMax: undefined, keys: ["nvml-gpu/blackwell_gfx_clock_mhz", "nvml-gpu/ada_gfx_clock_mhz", "xe-b70-power/gt_act_mhz"] },
      { title: "EcoFlow W", unit: " W", yMin: 0, yMax: undefined, keys: ["ecoflow/input_watts", "ecoflow/output_watts"] },
      { title: "EcoFlow battery %", unit: "%", yMin: 0, yMax: 100, keys: ["ecoflow/soc_percent"] },
    ]);
  });

  it("the EC duty scale turns 91 into 36 and 255 into 100", () => {
    const duty = GROUPS.find((g) => g.title === "Fan duty %");
    const pwm1 = duty?.series.find((s) => s.key === "ec/pwm1");
    expect(pwm1?.scale?.(91)).toBe(36);
    expect(pwm1?.scale?.(255)).toBe(100);
  });

  it("visibleGroups drops the PCIE duty series when ec/pwm4 is hidden", () => {
    const duty = visibleGroups(GROUPS, new Set(["ec/pwm4"])).find((g) => g.title === "Fan duty %");
    expect(duty?.series.map((s) => s.key)).toEqual(["ec/pwm1", "ec/pwm2", "ec/pwm3", "xe-b70/fan", "nvml-fan/blackwell_fan", "nvml-fan/ada_fan"]);
  });

  it("visibleGroups drops the Blackwell rpm series when its fan is hidden", () => {
    const rpm = visibleGroups(GROUPS, new Set(["nvml-fan/blackwell_fan"])).find((g) => g.title === "Fan speed rpm");
    expect(rpm?.series.map((s) => s.key)).toEqual(["ec/fan_cpu", "ec/fan_sys1", "ec/fan_sys2", "xe-b70/fan_rpm", "nvml-fan/ada_fan_rpm"]);
  });

  it("visibleGroups drops a group left with no series", () => {
    const titles = visibleGroups(GROUPS, new Set(["ecoflow/soc_percent"])).map((g) => g.title);
    expect(titles).not.toContain("EcoFlow battery %");
    expect(titles).toHaveLength(GROUPS.length - 1);
  });

  it("visibleGroups returns every group when nothing is hidden", () => {
    expect(visibleGroups(GROUPS, new Set())).toEqual(GROUPS);
  });

  it("downsample returns the same array at or under the limit", () => {
    const rows = [{ t: 1, r: { a: 1 } }, { t: 2, r: { a: 2 } }];
    expect(downsample(rows, 2)).toBe(rows);
  });

  it("downsample of 4 rows to 2 points averages pairs and keeps the last t", () => {
    const rows = [1, 3, 5, 7].map((a, i) => ({ t: i + 1, r: { a } }));
    expect(downsample(rows, 2)).toEqual([{ t: 2, r: { a: 2 } }, { t: 4, r: { a: 6 } }]);
  });

  it("downsample omits a key with no finite value in a bucket", () => {
    const rows = [{ t: 1, r: { a: 1, b: "x" } }, { t: 2, r: { a: 3, b: null } }];
    expect(downsample(rows, 1)).toEqual([{ t: 2, r: { a: 2 } }]);
  });
});

describe("journal model", () => {
  it("journalKind maps set, clear, write, plugin and trip, and any other event to other", () => {
    expect(journalKind({ event: "set" })).toBe("set");
    expect(journalKind({ event: "clear" })).toBe("clear");
    expect(journalKind({ event: "write" })).toBe("write");
    expect(journalKind({ event: "plugin" })).toBe("plugin");
    expect(journalKind({ event: "trip" })).toBe("trip");
    expect(journalKind({ event: "boot" })).toBe("other");
  });

  it("isNoopWrite is true only for a write whose old and new are equal", () => {
    expect(isNoopWrite({ event: "write", old: 170, new: 170 })).toBe(true);
    expect(isNoopWrite({ event: "write", old: 98, new: 77 })).toBe(false);
    expect(isNoopWrite({ event: "set", new: 88 })).toBe(false);
  });

  it("perMinute counts entries into minute buckets, oldest first", () => {
    const entries = [{ ts: 430 }, { ts: 500 }, { ts: 590 }, { ts: 599 }, { ts: "x" }].map((e) => e as Record<string, unknown>);
    expect(perMinute(entries, 600, 3)).toEqual([1, 1, 2]);
    expect(perMinute([{ ts: "599" }, { ts: NaN }, { ts: Infinity }], 600, 3)).toEqual([0, 0, 0]);
  });
});
