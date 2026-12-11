import { describe, expect, it } from "vitest";
import { DASH, FAN_ROWS } from "@/lib/board-model";
import { curveValueAt, fanViews } from "@/lib/fan-model";
import { ENTITY } from "@/lib/tokens";
import { SNAP_LIST, SNAP_STATUS } from "./fixtures/snap";

const byName = (list: unknown, status: unknown) => Object.fromEntries(fanViews(list, status).map((v) => [v.name, v]));

describe("fanViews on the live snapshot", () => {
  const v = byName(SNAP_LIST, SNAP_STATUS);

  it("reads each fan's rpm, duty, floor and speed text", () => {
    expect([v["CPU Fan"].rpm, v["CPU Fan"].dutyRaw, v["CPU Fan"].speedPct, v["CPU Fan"].floorPct]).toEqual([2433, 91, 36, 30]);
    expect(v["CPU Fan"].speedText).toBe("2,433 rpm");
    expect(v["CPU Fan"].subText).toBe("36% duty · 91 of 255");
    expect([v["SYS Fan 1"].speedPct, v["SYS Fan 1"].floorPct]).toEqual([80, 11]);
    expect(v["SYS Fan 2"].floorPct).toBe(20);
    expect(v["PCIE"].speedText).toBe("100%");
    expect(v["PCIE"].subText).toBe("no tachometer · duty 100%");
    expect(v["B70"].speedText).toBe("1,035 rpm");
    expect(v["Blackwell"]).toMatchObject({ speedPct: 30, floorPct: 30, speedText: "30%", subText: "rpm not read · duty 30%" });
    expect(v["Ada"]).toMatchObject({ speedPct: 38, floorPct: 38, speedText: "38%", subText: "rpm not read · duty 38%" });
  });

  it("gives each fan its driver label, in FAN_ROWS order", () => {
    expect(fanViews(SNAP_LIST, SNAP_STATUS).map((f) => f.driver.label)).toEqual([
      "policy: CPU curve", "BIOS", "policy: Ada curve", "BIOS", "unclaimed",
      "outside boardctl: rtx-fan-curve.service", "outside boardctl: ada-fan-curve.service",
    ]);
    expect(fanViews(SNAP_LIST, SNAP_STATUS).map((f) => f.name)).toEqual(FAN_ROWS.map((f) => f.name));
  });

  it("never shows a dash as the speed of a fan whose duty is known", () => {
    for (const f of fanViews(SNAP_LIST, SNAP_STATUS)) {
      if (f.dutyRaw !== null) expect(f.speedText).not.toBe(DASH);
    }
  });

  it("targets the curve at its input: CPU Fan 91 at 49 °C, SYS Fan 2 79 below the first point", () => {
    expect(v["CPU Fan"].curve).toEqual({ input: "ec/temp_cpu", inputValue: 49, target: 91 });
    expect(v["SYS Fan 2"].curve).toEqual({ input: "nvml-fan/ada_temp", inputValue: 44, target: 79 });
    expect(v["Blackwell"].curve).toBeNull();
  });
});

describe("fanViews rules", () => {
  it("falls back to the FAN_ROWS unit and the duty reading when the fan is not listed", () => {
    const ada = byName({ readings: { "nvml-fan/ada_fan": 35 } }, {}).Ada;
    expect(ada).toMatchObject({ speedPct: 35, floorPct: null, dutyMax: 100 });
  });

  it("takes the duty from the actuator value when there is no reading", () => {
    expect(byName({ actuators: { "ec/pwm1": { unit: "pwm", value: 40 } } }, {})["CPU Fan"].dutyRaw).toBe(40);
  });

  it("clamps a whole percent to 0..100 and converts the actuator min and floor", () => {
    const out = byName({ readings: { "ec/pwm1": 300 }, actuators: { "ec/pwm1": { unit: "pwm", min: 10, floor: 77 } } }, {})["CPU Fan"];
    expect(out.speedPct).toBe(100);
    expect(out.minPct).toBe(4);
    expect(out.floorPct).toBe(30);
  });

  it("gives a null target when the curve has no points", () => {
    const status = { clients: { policy: { profile: "b", profiles: { b: { "ec/pwm1": { input: "ec/temp_cpu", points: [] } } } } } };
    const out = byName({ readings: { "ec/temp_cpu": 49 } }, status)["CPU Fan"];
    expect(out.curve).toEqual({ input: "ec/temp_cpu", inputValue: 49, target: null });
  });
});

describe("fanViews subtext, empty data and colour", () => {
  it("says duty is unknown when a fan has a tachometer but no duty reading", () => {
    const cpu = byName({ readings: { "ec/fan_cpu": 1800 } }, {})["CPU Fan"];
    expect(cpu.subText).toBe("duty —");
    expect(cpu.speedText).toBe("1,800 rpm");
  });

  it("shows a dash for speed, sub text and floor when nothing is reported", () => {
    const blackwell = byName({}, {}).Blackwell;
    expect(blackwell).toMatchObject({ speedPct: null, floorPct: null, speedText: DASH, subText: DASH });
  });

  it("colours each fan by its entity colour", () => {
    const colours = Object.fromEntries(fanViews({}, {}).map((f) => [f.name, f.color]));
    expect(colours).toEqual({
      "CPU Fan": ENTITY.cpu, "SYS Fan 1": ENTITY.sys1, "SYS Fan 2": ENTITY.sys2, PCIE: ENTITY.pcie,
      B70: ENTITY.b70, Blackwell: ENTITY.blackwell, Ada: ENTITY.ada,
    });
  });
});

describe("fanViews rpm range, rpm reading and hidden fans", () => {
  it("hides the fans the config lists and keeps the rest in order", () => {
    const status = { clients: { ui: { hide_fans: ["ec/pwm4"] } } };
    expect(fanViews(SNAP_LIST, status).map((f) => f.name)).toEqual(["CPU Fan", "SYS Fan 1", "SYS Fan 2", "B70", "Blackwell", "Ada"]);
  });

  it("shows a Blackwell rpm with its duty and the config range", () => {
    const list = { readings: { "nvml-fan/blackwell_fan_rpm": 5123, "nvml-fan/blackwell_fan": 70 } };
    const status = { clients: { ui: { fan_rpm: { "nvml-fan/blackwell_fan": { min: 3600, max: 7300 } } } } };
    expect(byName(list, status).Blackwell).toMatchObject({ speedText: "5,123 rpm", subText: "70% duty · range 3,600–7,300 rpm" });
  });

  it("shows only the config max for Ada", () => {
    const list = { readings: { "nvml-fan/ada_fan_rpm": 3000, "nvml-fan/ada_fan": 38 } };
    const status = { clients: { ui: { fan_rpm: { "nvml-fan/ada_fan": { max: 8000 } } } } };
    expect(byName(list, status).Ada.subText).toBe("38% duty · max 8,000 rpm");
  });

  it("shows only the dash, with no range suffix, when a fan has no duty and no rpm", () => {
    const status = { clients: { ui: { fan_rpm: { "nvml-fan/ada_fan": { max: 8000 } } } } };
    expect(byName({}, status).Ada.subText).toBe(DASH);
  });

  it("takes the B70 rpmMax from its hwmon reading when there is no config max", () => {
    expect(byName({ readings: { "xe-b70/fan_rpm_max": 4980 } }, {}).B70.rpmMax).toBe(4980);
  });

  it("prefers the config max over the B70 reading", () => {
    const status = { clients: { ui: { fan_rpm: { "xe-b70/fan": { max: 5000 } } } } };
    expect(byName({ readings: { "xe-b70/fan_rpm_max": 4980 } }, status).B70.rpmMax).toBe(5000);
  });
});

describe("curveValueAt", () => {
  const pts: [number, number][] = [[45, 77], [60, 128], [72, 191], [82, 255]];
  it("interpolates linearly between neighbours and holds flat beyond either end", () => {
    expect(curveValueAt(pts, 49)).toBeCloseTo(90.6, 5);
    expect(curveValueAt(pts, 30)).toBe(77);
    expect(curveValueAt(pts, 90)).toBe(255);
    expect(curveValueAt(pts, 60)).toBe(128);
    expect(curveValueAt([], 5)).toBeNull();
  });
});
