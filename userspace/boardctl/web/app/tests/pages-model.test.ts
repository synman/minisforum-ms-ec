// P2 and P6 at the model level: the one body a Confirm posts, and the plugin switch object.
import { describe, expect, it } from "vitest";
import { configPutBody, pluginBody, pluginRows, policyCurves } from "@/lib/pages-model";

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
