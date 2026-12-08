import { describe, expect, it } from "vitest";
import { GROUPS, HISTORY_KEYS, downsample } from "@/lib/history-model";
import { isNoopWrite, journalKind, perMinute } from "@/lib/journal-model";

describe("history model", () => {
  it("HISTORY_KEYS has 27 unique keys and at most 32", () => {
    expect(HISTORY_KEYS).toHaveLength(27);
    expect(new Set(HISTORY_KEYS).size).toBe(27);
    expect(HISTORY_KEYS.length).toBeLessThanOrEqual(32);
    expect(HISTORY_KEYS[0]).toBe("hwmon-ro/thermal.x86_pkg_temp.thermal_zone4");
    expect(HISTORY_KEYS).toContain("ec/pwm4");
    expect(HISTORY_KEYS).toContain("ecoflow/soc_percent");
  });

  it("GROUPS titles are in page order", () => {
    expect(GROUPS.map((g) => g.title)).toEqual(["Temperatures °C", "Power W", "Fan speed rpm", "Fan duty %", "GPU clocks MHz", "EcoFlow"]);
  });

  it("the EC duty scale turns 91 into 36 and 255 into 100", () => {
    const duty = GROUPS.find((g) => g.title === "Fan duty %");
    const pwm1 = duty?.series.find((s) => s.key === "ec/pwm1");
    expect(pwm1?.scale?.(91)).toBe(36);
    expect(pwm1?.scale?.(255)).toBe(100);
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
