// P2 and P6 at the model level: the one body a Confirm posts, and the plugin switch object.
import { describe, expect, it } from "vitest";
import { configPutBody, journalLine, journalRows, pluginBody, pluginRows, policyCurves, powerModel } from "@/lib/pages-model";

// 2026-12-07 16:29:58 in America/New_York (EST, UTC-5).
const TS = Date.UTC(2026, 11, 7, 21, 29, 58) / 1000;

describe("journal rows and lines", () => {
  it("journalRows returns the entries newest first, and null without an entries array", () => {
    const rows = journalRows({ ok: true, entries: [{ ts: 1, event: "a" }, { ts: 2, event: "b" }], skipped: 0 });
    expect(rows?.map((r) => r.event)).toEqual(["b", "a"]);
    expect(journalRows({ ok: true })).toBeNull();
    expect(journalRows({ entries: "x" })).toBeNull();
  });

  it("journalLine prints a set as time, event, key, old→new, (reason) and source", () => {
    expect(journalLine({ ts: TS, event: "set", key: "ec/pwm2", old: 118, new: 120, reason: "cpu curve", source: "policy" }))
      .toBe("16:29:58 set ec/pwm2 118→120 (cpu curve) policy");
  });

  it("journalLine shows a missing old side as nothing, and a plugin by name", () => {
    expect(journalLine({ ts: TS, event: "plugin", name: "ecoflow", new: "faulted" })).toBe("16:29:58 plugin ecoflow →faulted");
    expect(journalLine({ event: "trip", new: 120 })).toBe("--:--:-- trip →120");
  });
});

const DOC = {
  budget_w: 400,
  journal: "/var/log/x",
  clients: {
    alerts: { hot: { above: 90 } },
    policy: {
      period_s: 2,
      profile: "quiet",
      profiles: {
        quiet: {
          "ec/pwm1": { input: "ec/temp_cpu", points: [[30, 40], [60, 120], [90, 200]], hysteresis: 3 },
          "ec/pwm2": { input: "nvml-fan/ada_temp", points: [[30, 0], [80, 100]] },
        },
      },
    },
  },
};

describe("P2: the sent doc is the fetched doc with exactly one curve changed", () => {
  it("deep-equals everything else", () => {
    const expect_ = ["sig"];
    const body = JSON.parse(configPutBody(DOC, expect_, "quiet", "ec/pwm1", [[30, 40], [61, 121], [90, 200]]) ?? "null");
    const want = structuredClone(DOC);
    want.clients.policy.profiles.quiet["ec/pwm1"] = { input: "ec/temp_cpu", points: [[30, 40], [61, 121], [90, 200]], hysteresis: 3 };
    expect(body.op).toBe("config_put");
    expect(body.expect).toEqual(expect_);
    expect(body.doc).toEqual(want);
  });
  it("returns null for a curve the doc does not hold", () => {
    expect(configPutBody(DOC, "sig", "quiet", "nope/x", [[30, 40], [60, 1]])).toBeNull();
  });
  it("lists the active profile's curves", () => {
    const p = policyCurves(DOC);
    expect(p?.profile).toBe("quiet");
    expect(p?.curves.map((c) => c.key)).toEqual(["ec/pwm1", "ec/pwm2"]);
  });
  it("reads the active profile, not the first one", () => {
    const doc = structuredClone(DOC);
    doc.clients.policy.profile = "night";
    (doc.clients.policy.profiles as Record<string, unknown>).night = { "cpu/x": { input: "a/b", points: [[1, 1], [2, 2]] } };
    const p = policyCurves(doc);
    expect(p?.profile).toBe("night");
    expect(p?.curves.map((c) => c.key)).toEqual(["cpu/x"]);
  });
});

describe("P6: a plugin switch sends exactly the previewed object", () => {
  it("enables a plugin that is off or skipped and disables one that runs", () => {
    const rows = pluginRows({ plugins: { ec: { state: "off" }, cpu: { state: "skipped" }, xe: { state: "running" } } }, {});
    expect(Object.fromEntries(rows.map((r) => [r.name, r.enable]))).toEqual({ ec: true, cpu: true, xe: false });
  });
  it("builds one canonical body per toggle", () => {
    expect(pluginBody("ec", true)).toBe('{"enabled":true,"name":"ec","op":"plugin"}');
    expect(pluginBody("ec", false)).toBe('{"enabled":false,"name":"ec","op":"plugin"}');
  });
});

describe("the budget sum is B + A + PL2 against budget_w, never PL1", () => {
  it("sums the Blackwell, Ada and PL2 limits, and the board draw counts the CPU package once", () => {
    const status = { budget: { state: "ok", reason: "r", split: {
      "nvml-gpu/blackwell_power_limit_w": 110, "nvml-gpu/ada_power_limit_w": 80, "cpu-power/pl1_w": 100, "cpu-power/pl2_w": 170,
    } } };
    const list = { readings: {
      "nvml-gpu/blackwell_power_draw_w": 96, "nvml-gpu/ada_power_draw_w": 62, "cpu/rapl.package-0.power_w": 38, "cpu-power/pl1_w": 99,
    } };
    const m = powerModel(status, list, { budget_w: 400 });
    expect(m.limitSum).toBe(360);
    expect(m.boardDraw).toBe(96 + 62 + 38);
    expect(m.cap).toBe(400);
  });
});
