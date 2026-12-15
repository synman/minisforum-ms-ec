import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { changeRows, changeWarnings, showValue } from "@/lib/config-diff";
import { CORE_GROUPS, ownerTab } from "@/lib/config-sections";
import { leafPaths, type SchemaReply } from "@/lib/config-schema";

const fixture = JSON.parse(
  readFileSync(resolve(process.cwd(), "tests/fixtures/config-fixture.json"), "utf8"),
) as { schema: SchemaReply; defaults: Record<string, unknown>; live: Record<string, unknown> };
const schema = fixture.schema;
const DEFAULTS = fixture.defaults;

describe("config diff", () => {
  it("changeRows lists changed, added and removed", () => {
    const after = structuredClone(fixture.live) as Record<string, unknown>;
    after.tick_s = 2;
    delete after.split_w;
    after.vault_check_s = 90;
    const rows = changeRows(schema, fixture.live, after);
    expect(rows.map((r) => [r.kind, r.label, r.before, r.after])).toEqual([
      ["removed", "GPU share of the budget", "{\"nvml-gpu/ada_power_limit_w\":80,\"nvml-gpu/blackwell_power_limit_w\":110}", "removed"],
      ["changed", "Tick", "5", "2"],
      ["added", "Full config check", "—", "90"],
    ]);
  });

  it("showValue forms", () => {
    expect(showValue(undefined)).toBe("—");
    expect(showValue("text")).toBe("text");
    expect(showValue(5)).toBe("5");
    expect(showValue(null)).toBe("null");
    const long = showValue(Array.from({ length: 60 }, (_, i) => i));
    expect(long.endsWith("…")).toBe(true);
    expect(long.length).toBe(81);
  });

  it("warns: Released to its BIOS", () => {
    expect(changeWarnings(schema, { manage: ["ec/pwm1"] }, { manage: [] }, DEFAULTS)).toEqual([
      "Released to its BIOS, firmware or driver: ec/pwm1.",
    ]);
  });

  it("warns: Over-temperature trip removed", () => {
    expect(changeWarnings(schema, { trips: { "ec/temp_cpu": 86 } }, { trips: {} }, DEFAULTS)).toEqual([
      "Over-temperature trip removed for: ec/temp_cpu.",
    ]);
  });

  it("warns: Changing the plugins folder", () => {
    expect(changeWarnings(schema, { plugins_dir: "/a" }, { plugins_dir: "/b" }, DEFAULTS)).toEqual([
      "Changing the plugins folder releases every managed key and reloads every plugin.",
    ]);
  });

  it("warns: The socket path applies", () => {
    expect(changeWarnings(schema, { socket: "/a" }, { socket: "/b" }, DEFAULTS)).toEqual([
      "The socket path applies when the daemon next starts. Every client must then use the new path.",
    ]);
  });

  it("warns: The write group's hold", () => {
    expect(changeWarnings(schema, { write_group: "a" }, { write_group: "b" }, DEFAULTS)).toEqual([
      "The write group's hold on the socket file applies when the daemon next starts.",
    ]);
  });

  it("warns: Alerts settings are removed", () => {
    expect(changeWarnings(schema, { clients: { alerts: { min_gap_s: 300 } } }, { clients: {} }, DEFAULTS)).toEqual([
      "Alerts settings are removed, so it stops.",
    ]);
  });

  it("warns: one removed section warns, a kept section does not", () => {
    const before = { clients: { alerts: { min_gap_s: 300 }, drift: { period_s: 60 } } };
    const after = { clients: { drift: { period_s: 60 } } };
    expect(changeWarnings(schema, before, after, DEFAULTS)).toEqual([
      "Alerts settings are removed, so it stops.",
    ]);
  });

  it("warns: This is the system default", () => {
    const warnings = changeWarnings(schema, { ...structuredClone(DEFAULTS), tick_s: 2 }, structuredClone(DEFAULTS), DEFAULTS);
    expect(warnings.length).toBe(1);
    expect(warnings[0].startsWith("This is the system default.")).toBe(true);
  });

  it("no warning for a plain number change", () => {
    expect(changeWarnings(schema, { tick_s: 1 }, { tick_s: 2 }, DEFAULTS)).toEqual([]);
  });

  it("ownerTab routes every leaf path", () => {
    expect(ownerTab(["tick_s"])).toBe("board");
    expect(ownerTab(["clients", "policy", "profiles"])).toBe("policy");
    expect(ownerTab(["clients", "drift", "checks"])).toBe("modules");
    expect(ownerTab(["plugins", "ec"])).toBe("modules");
    expect(leafPaths(schema).some((p) => ownerTab(p) === "baseline")).toBe(false);
  });

  it("CORE_GROUPS holds 22 keys once each", () => {
    const keys = CORE_GROUPS.flatMap((g) => g.keys);
    expect(keys.length).toBe(22);
    expect(new Set(keys).size).toBe(22);
    expect(keys.includes("plugins") || keys.includes("clients")).toBe(false);
  });
});
