import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { DAEMON_OPS, FakeBridge, WRITE_OPS } from "./helpers";
import { GET as status } from "@/app/api/board/status/route";
import { GET as journal } from "@/app/api/board/journal/route";
import { GET as list } from "@/app/api/board/list/route";
import { POST as write } from "@/app/api/board/write/route";
import { GET as configSchema } from "@/app/api/board/config/schema/route";
import { POST as configCheck } from "@/app/api/board/config/check/route";
import { GET as configDefaults } from "@/app/api/board/config/defaults/route";
import { GET as configVersions } from "@/app/api/board/config/versions/route";
import { signSession, SESSION_COOKIE } from "@/lib/session";
import { daemonCall, DAEMON_OPS as BRIDGE_DAEMON_OPS } from "@/lib/bridge";
import {
  overview, splitRows, stockText, boardDrawW, actuatorRows, fanRows, statusChips,
  fanDriver, policyCurveOf, requestLabel, fanUi,
} from "@/lib/board-model";
import { SNAP_LIST, SNAP_STATUS } from "./fixtures/snap";

const bridge = new FakeBridge();
const cookie = { cookie: `${SESSION_COOKIE}=${signSession("shell")}` };

const postWrite = (body: unknown, headers: Record<string, string> = cookie) =>
  new Request("https://board.shellware.com/api/board/write", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...headers },
    body: typeof body === "string" ? body : JSON.stringify(body),
  });

const getWith = (headers: Record<string, string> = cookie) =>
  new Request("https://board.shellware.com/api/board/status", { headers });

beforeAll(async () => {
  await bridge.start();
});

afterAll(async () => {
  await bridge.stop();
});

describe("board routes need a session first", () => {
  it("answers 401 and reaches neither the bridge nor the daemon without a session", async () => {
    const before = bridge.calls.length;
    expect((await status(getWith({}))).status).toBe(401);
    expect((await list(getWith({}))).status).toBe(401);
    expect((await write(postWrite({ op: "set", key: "k", value: 1, persist: true }, {}))).status).toBe(401);
    expect(bridge.calls.length).toBe(before);
  });

  it("answers 401 for a forged session cookie", async () => {
    const before = bridge.calls.length;
    const forged = { cookie: `${SESSION_COOKIE}=eyJ1c2VyIjoic2hlbGwifQ.AAAA` };
    expect((await status(getWith(forged))).status).toBe(401);
    expect(bridge.calls.length).toBe(before);
  });
});

describe("bridge surface (W3)", () => {
  it("reads go through the daemon as status and list", async () => {
    expect((await status(getWith())).status).toBe(200);
    expect((await list(getWith())).status).toBe(200);
    const ops = bridge.daemonCalls.map((c) => c.op);
    expect(ops).toEqual(expect.arrayContaining(["status", "list"]));
  });

  it("writes accept only set, clear, plugin and config_put, and forward the object unchanged", async () => {
    const before = bridge.daemonCalls.length;
    for (const op of ["get", "status", "list"]) {
      expect((await write(postWrite({ op, key: "k" }))).status).toBe(400);
    }
    expect((await write(postWrite([{ op: "set" }]))).status).toBe(400);
    expect((await write(postWrite("not json"))).status).toBe(400);
    expect(bridge.daemonCalls.length).toBe(before);

    const body = { op: "set", key: "nvml-gpu/blackwell", value: 75, persist: true, reason: "test" };
    expect((await write(postWrite(body))).status).toBe(200);
    expect(bridge.daemonCalls.at(-1)?.body).toEqual(body);
  });

  it("daemonCall refuses an op outside the thirteen without a bridge call", async () => {
    const before = bridge.calls.length;
    const reply = await daemonCall({ op: "reboot" });
    expect(reply.status).toBe(400);
    expect(bridge.calls.length).toBe(before);
  });

  it("daemonCall forwards the journal op to the bridge, not a refusal", async () => {
    const before = bridge.daemonCalls.length;
    const reply = await daemonCall({ op: "journal", n: 1 });
    expect(reply.status).toBe(200);
    expect(bridge.daemonCalls.length).toBe(before + 1);
    expect(bridge.daemonCalls.at(-1)?.op).toBe("journal");
  });

  it("the journal route sends op journal with n 200 to the daemon, and 401 without a session", async () => {
    const before = bridge.daemonCalls.length;
    expect((await journal(getWith({}))).status).toBe(401);
    expect(bridge.daemonCalls.length).toBe(before);
    const res = await journal(getWith());
    expect(res.status).toBe(200);
    expect(bridge.daemonCalls.at(-1)?.body).toEqual({ op: "journal", n: 200 });
  });

  it("only the thirteen daemon ops and only the four write ops ever reach the bridge", async () => {
    expect(DAEMON_OPS).toHaveLength(13);
    expect(BRIDGE_DAEMON_OPS).toHaveLength(13);
    expect(BRIDGE_DAEMON_OPS).toContain("journal");
    expect(WRITE_OPS).toHaveLength(4);
    for (const call of bridge.daemonCalls) {
      expect(DAEMON_OPS).toContain(call.op);
    }
  });

  it("config schema route needs a session", async () => {
    const before = bridge.daemonCalls.length;
    const res = await configSchema(getWith({}));
    expect(res.status).toBe(401);
    expect(await res.json()).toEqual({ ok: false, error: "unauthorized" });
    expect(bridge.daemonCalls.length).toBe(before);
  });

  it("config check route needs a session", async () => {
    const before = bridge.daemonCalls.length;
    const res = await configCheck(postWrite({ doc: {} }, {}));
    expect(res.status).toBe(401);
    expect(await res.json()).toEqual({ ok: false, error: "unauthorized" });
    expect(bridge.daemonCalls.length).toBe(before);
  });

  it("config defaults route needs a session", async () => {
    const before = bridge.daemonCalls.length;
    const res = await configDefaults(getWith({}));
    expect(res.status).toBe(401);
    expect(await res.json()).toEqual({ ok: false, error: "unauthorized" });
    expect(bridge.daemonCalls.length).toBe(before);
  });

  it("config versions route needs a session", async () => {
    const before = bridge.daemonCalls.length;
    const res = await configVersions(getWith({}));
    expect(res.status).toBe(401);
    expect(await res.json()).toEqual({ ok: false, error: "unauthorized" });
    expect(bridge.daemonCalls.length).toBe(before);
  });

  it("config schema route sends config_schema", async () => {
    const res = await configSchema(getWith());
    expect(res.status).toBe(200);
    expect(bridge.daemonCalls.at(-1)?.body).toEqual({ op: "config_schema" });
  });

  it("config defaults route sends config_defaults", async () => {
    const res = await configDefaults(getWith());
    expect(res.status).toBe(200);
    expect(bridge.daemonCalls.at(-1)?.body).toEqual({ op: "config_defaults" });
  });

  it("config check route sends the doc", async () => {
    const res = await configCheck(postWrite({ doc: { tick_s: 2 } }));
    expect(res.status).toBe(200);
    expect(bridge.daemonCalls.at(-1)?.body).toEqual({ op: "config_check", doc: { tick_s: 2 } });
  });

  it("config check route refuses a body without doc", async () => {
    const before = bridge.daemonCalls.length;
    for (const body of [{}, "nope"]) {
      const res = await configCheck(postWrite(body));
      expect(res.status).toBe(400);
      expect(await res.json()).toEqual({ ok: false, error: "body must be a JSON object with doc" });
    }
    expect(bridge.daemonCalls.length).toBe(before);
  });

  it("config check route is not a write", async () => {
    await configCheck(postWrite({ doc: {} }));
    expect(bridge.daemonCalls.at(-1)?.op).toBe("config_check");
    expect(WRITE_OPS).not.toContain("config_check");
  });

  it("config versions route lists", async () => {
    const res = await configVersions(getWith());
    expect(res.status).toBe(200);
    expect(bridge.daemonCalls.at(-1)?.body).toEqual({ op: "config_versions" });
  });

  it("config versions route reads one", async () => {
    const id = "1765771200000-0123456789ab";
    const req = new Request(`https://board.shellware.com/api/board/config/versions?id=${id}`, { headers: cookie });
    const res = await configVersions(req);
    expect(res.status).toBe(200);
    expect(bridge.daemonCalls.at(-1)?.body).toEqual({ op: "config_version", id });
  });

  it("the browser bundle never imports the bridge, webauthn or session server code, nor reads the token", () => {
    const root = new URL("../", import.meta.url).pathname;
    const files: string[] = [];
    const walk = (dir: string) => {
      for (const name of readdirSync(dir)) {
        const p = join(dir, name);
        if (name === "node_modules" || name === ".next") continue;
        if (statSync(p).isDirectory()) walk(p);
        else if (/\.(tsx?|mts)$/.test(name)) files.push(p);
      }
    };
    for (const dir of ["app", "components", "lib"]) walk(join(root, dir));
    const clientFiles = files.filter((f) => readFileSync(f, "utf8").includes('"use client"'));
    expect(clientFiles.length).toBeGreaterThan(0);
    for (const f of clientFiles) {
      const src = readFileSync(f, "utf8");
      expect(src, f).not.toMatch(/lib\/(bridge|webauthn|session)/);
      expect(src, f).not.toMatch(/BRIDGE_TOKEN_FILE|bridge-token|Authorization/);
    }
  });
});

describe("stock and rendering (W4, W7)", () => {
  it("shows floor as stock and a dash when floor is absent", () => {
    expect(stockText(0)).toBe("0");
    expect(stockText(40)).toBe("40");
    expect(stockText(null)).toBe("—");
    expect(stockText(undefined)).toBe("—");
    expect(stockText("40")).toBe("—");
    const rows = actuatorRows({ actuators: { "plugin/fan": { value: 120, min: 0, max: 255 } } }, null);
    expect(rows[0].stock).toBe("—");
  });

  it("renders at least ten malformed shapes without throwing", () => {
    const shapes: unknown[] = [
      null,
      undefined,
      42,
      "text",
      [],
      { plugins: null, budget: null, tripped: "x", requests: "x" },
      { plugins: { a: null, b: { state: 7 } }, budget: { state: null, split: [1, 2] } },
      { budget: { split: { "CPU PL1": "lots", Blackwell: null } } },
      { tripped: {}, requests: { k: null } },
      { actuators: { k: null, j: { value: "x", floor: null, min: "a", max: {} } } },
      { readings: { "cpu/rapl.package0.power_w": "hot", "nvml-gpu/blackwell_power_draw_w": null } },
      { actuators: [1, 2, 3], readings: [] },
    ];
    for (const status of shapes) {
      for (const list of shapes) {
        const model = overview(status, list);
        expect(Array.isArray(model.actuators)).toBe(true);
        expect(Array.isArray(model.splits)).toBe(true);
        expect(Array.isArray(model.fans)).toBe(true);
      }
    }
  });

  it("derives split draws from the real plugin ids", () => {
    const status = {
      budget: {
        state: "on",
        split: {
          "nvml-gpu/blackwell_power_limit_w": 110,
          "nvml-gpu/ada_power_limit_w": 80,
          "cpu-power/pl1_w": 100,
          "cpu-power/pl2_w": 170,
        },
      },
    };
    const list = {
      readings: {
        "nvml-gpu/blackwell_power_draw_w": 96,
        "nvml-gpu/ada_power_draw_w": 62,
        "cpu/rapl.package-0.power_w": 40,
        "cpu/rapl.package-1.power_w": 31,
      },
    };
    const rows = splitRows(status, list);
    expect(rows.find((r) => r.key === "nvml-gpu/blackwell_power_limit_w")).toEqual({
      key: "nvml-gpu/blackwell_power_limit_w",
      limit: 110,
      draw: 96,
    });
    expect(rows.find((r) => r.key === "nvml-gpu/ada_power_limit_w")?.draw).toBe(62);
    expect(rows.find((r) => r.key === "cpu-power/pl1_w")?.draw).toBe(71);
    expect(rows.find((r) => r.key === "cpu-power/pl2_w")?.draw).toBe(71);
    expect(boardDrawW(list)).toBe(96 + 62 + 40 + 31);
    expect(boardDrawW({})).toBeNull();
  });

  it("board draw and the budget limit sum are null when any part is missing, never a partial sum", () => {
    const draws = { "nvml-gpu/blackwell_power_draw_w": 96, "nvml-gpu/ada_power_draw_w": 62, "cpu/rapl.package-0.power_w": 40 };
    expect(boardDrawW({ readings: draws })).toBe(198);
    expect(boardDrawW({ readings: { ...draws, "cpu/rapl.package-0.power_w": undefined } })).toBeNull();
    expect(boardDrawW({ readings: { ...draws, "nvml-gpu/ada_power_draw_w": undefined } })).toBeNull();
    const split = { "nvml-gpu/blackwell_power_limit_w": 110, "nvml-gpu/ada_power_limit_w": 80, "cpu-power/pl2_w": 170 };
    expect(overview({ budget: { split } }, {}).splitLimitSumW).toBe(360);
    expect(overview({ budget: { split: { ...split, "cpu-power/pl2_w": undefined } } }, {}).splitLimitSumW).toBeNull();
    const { "cpu-power/pl2_w": _dropped, ...noPl2 } = split;
    expect(overview({ budget: { split: noPl2 } }, {}).splitLimitSumW).toBeNull();
  });

  it("takes Source from the request kind, or a dash when nothing requests the actuator", () => {
    const list = {
      actuators: {
        "ec/pwm1": { value: 120, min: 0, max: 255, unit: "pwm", floor: 0, owner: "ec" },
        "nvml-gpu/ada_power_limit_w": { value: 80, min: 50, max: 90, unit: "W", floor: 50, owner: "ultra" },
      },
    };
    const status = { requests: { "ec/pwm1": { kind: "curve", value: 130 } } };
    const rows = actuatorRows(list, status);
    expect(rows.find((r) => r.key === "ec/pwm1")?.source).toBe("curve");
    expect(rows.find((r) => r.key === "ec/pwm1")?.target).toBe("130");
    expect(rows.find((r) => r.key === "nvml-gpu/ada_power_limit_w")?.source).toBe("—");
  });

  it("builds fan rows from the real ec and xe-b70 ids", () => {
    const list = {
      readings: { "ec/fan_cpu": 1840, "ec/pwm1": 120, "ec/fan_sys1": 1320, "ec/pwm2": 160, "xe-b70/fan": 97 },
    };
    const rows = fanRows(list, { requests: { "ec/pwm1": { kind: "policy: CPU curve" } } });
    expect(rows.find((r) => r.name === "CPU Fan")).toEqual({
      name: "CPU Fan",
      rpm: "1840",
      pwm: "120",
      drivenBy: "policy: CPU curve",
    });
    expect(rows.find((r) => r.name === "SYS Fan 1")?.rpm).toBe("1320");
    expect(rows.find((r) => r.name === "SYS Fan 2")?.rpm).toBe("—");
    expect(rows.find((r) => r.name === "B70")?.pwm).toBe("38%");
  });

  it("shows the GPU fan duties as percent and a missing duty as a dash, with no rpm", () => {
    const list = { readings: { "nvml-fan/blackwell_fan": 30 } };
    const rows = fanRows(list, { requests: {} });
    expect(rows.find((r) => r.name === "Blackwell")).toEqual({
      name: "Blackwell",
      rpm: "—",
      pwm: "30%",
      drivenBy: "outside boardctl: rtx-fan-curve.service",
    });
    expect(rows.find((r) => r.name === "Ada")).toEqual({
      name: "Ada",
      rpm: "—",
      pwm: "—",
      drivenBy: "outside boardctl: ada-fan-curve.service",
    });
  });

  it("names the policy curve by its input label, BIOS for EC duties with no request, unclaimed otherwise", () => {
    const status = {
      clients: { policy: { profile: "balanced", profiles: { balanced: { "ec/pwm1": { input: "ec/temp_cpu" } } } } },
      requests: { "ec/pwm1": { kind: "policy" } },
    };
    const rows = fanRows({ readings: {} }, status);
    expect(rows.find((r) => r.name === "CPU Fan")?.drivenBy).toBe("policy: CPU curve");
    expect(rows.find((r) => r.name === "SYS Fan 1")?.drivenBy).toBe("BIOS");
    expect(rows.find((r) => r.name === "B70")?.drivenBy).toBe("unclaimed");
    const noEntry = fanRows({ readings: {} }, { ...status, clients: { policy: { profile: "balanced", profiles: {} } } });
    expect(noEntry.find((r) => r.name === "CPU Fan")?.drivenBy).toBe("policy");
    const config = fanRows({ readings: {} }, { requests: { "ec/pwm2": { kind: "config" } } });
    expect(config.find((r) => r.name === "SYS Fan 1")?.drivenBy).toBe("config");
  });

  it("shows the B70 duty as a percent of 255, and a dash when missing", () => {
    const pwmOf = (v: unknown) => fanRows({ readings: { "xe-b70/fan": v } }, {}).find((r) => r.name === "B70")?.pwm;
    expect(pwmOf(51)).toBe("20%");
    expect(pwmOf(255)).toBe("100%");
    expect(pwmOf(undefined)).toBe("—");
  });

  it("statusChips returns the chip values overview() returns, and overview reuses them", () => {
    const status = {
      plugins: { ec: { state: "running" }, xe: { state: "faulted" } },
      budget: { state: "enforcing" },
      budget_w: 400,
      tripped: [],
      commit: "9f3c2ab0d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6",
      clients: { policy: {}, drift: {} },
    };
    expect(statusChips(status)).toEqual({
      pluginsRunning: 1,
      pluginsTotal: 2,
      pluginsFaulted: 1,
      budgetW: 400,
      budgetState: "enforcing",
      policy: true,
      drift: "configured",
      tripped: null,
      commit: "9f3c2ab0d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6",
    });
    const model = overview(status, {});
    expect(model).toMatchObject(statusChips(status));
    expect(statusChips({ tripped: { x: 1 } }).tripped).toBe("tripped");
  });

  it("reads thermals and EcoFlow input from the real reading ids", () => {
    const list = {
      readings: {
        "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4": 61,
        "nvml-fan/blackwell_temp": 52,
        "nvml-fan/ada_temp": 47,
        "hwmon-ro/xe.0000:89:00.0.temp1": 58,
        "ecoflow/input_watts": 312,
        "ecoflow/soc_percent": 84,
      },
    };
    const model = overview({}, list);
    expect(model.cpuPackageC).toBe(61);
    expect(model.hottestGpu).toEqual({ c: 58, name: "B70" });
    expect(model.ecoflowInputW).toBe(312);
    expect(model.ecoflowBatteryPct).toBe(84);
  });

  it("carries commit, tick, budget watts and drift from status, and nulls them when absent", () => {
    const present = overview(
      { tick_s: 1, budget_w: 285, commit: "9f3c2ab0d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6", clients: { drift: {} } },
      {},
    );
    expect(present.commit).toBe("9f3c2ab0d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6");
    expect(present.tickS).toBe(1);
    expect(present.budgetW).toBe(285);
    expect(present.drift).toBe("configured");
    const absent = overview({}, {});
    expect(absent.commit).toBeNull();
    expect(absent.tickS).toBeNull();
    expect(absent.budgetW).toBeNull();
    expect(absent.drift).toBe("absent");
  });
});

describe("fan driver rule (P3)", () => {
  it("names the driver of each fan on the live snapshot", () => {
    expect(fanDriver(SNAP_STATUS, "ec/pwm1")).toEqual({ kind: "policy", label: "policy: CPU curve", input: "ec/temp_cpu" });
    expect(fanDriver(SNAP_STATUS, "ec/pwm2")).toEqual({ kind: "bios", label: "BIOS", input: null });
    expect(fanDriver(SNAP_STATUS, "ec/pwm3")).toEqual({ kind: "policy", label: "policy: Ada curve", input: "nvml-fan/ada_temp" });
    expect(fanDriver(SNAP_STATUS, "ec/pwm4").label).toBe("BIOS");
    expect(fanDriver(SNAP_STATUS, "xe-b70/fan").label).toBe("unclaimed");
    expect(fanDriver(SNAP_STATUS, "nvml-fan/blackwell_fan").label).toBe("outside boardctl: rtx-fan-curve.service");
    expect(fanDriver(SNAP_STATUS, "nvml-fan/ada_fan").label).toBe("outside boardctl: ada-fan-curve.service");
  });

  it("labels a transient with no curve in the active profile by its source, or transient when none is recorded", () => {
    const status = { requests: { "ec/pwm2": { kind: "transient", value: 90 } }, transient: { "ec/pwm2": { value: 90, source: "uid 1000" } } };
    expect(fanDriver(status, "ec/pwm2")).toEqual({ kind: "manual", label: "manual: uid 1000", input: null });
    expect(fanDriver({ requests: { "ec/pwm2": { kind: "transient", value: 90 } } }, "ec/pwm2").label).toBe("manual: transient");
  });

  it("maps every policy input through INPUT_LABELS, including the two P3 additions", () => {
    const policy = (input: string) => ({ clients: { policy: { profile: "b", profiles: { b: { "ec/pwm2": { input } } } } } });
    const req = { requests: { "ec/pwm2": { kind: "policy", value: 1 } } };
    expect(fanDriver({ ...req, ...policy("ec/temp_board2") }, "ec/pwm2").label).toBe("policy: EC sys2 curve");
    expect(fanDriver({ ...req, ...policy("xe-b70-power/busy") }, "ec/pwm2").label).toBe("policy: B70 busy curve");
  });

  it("reads only a curve with a non-empty input, and keeps only numeric point pairs", () => {
    const entry = (e: unknown) => ({ clients: { policy: { profile: "p", profiles: { p: { k: e } } } } });
    expect(policyCurveOf(entry({ input: "ec/temp_cpu", points: [[1, 2], ["x", 3], [4]] }), "k")).toEqual({ input: "ec/temp_cpu", points: [[1, 2]] });
    expect(policyCurveOf(entry({ input: "" }), "k")).toBeNull();
    expect(policyCurveOf(entry([]), "k")).toBeNull();
    expect(policyCurveOf({ clients: { policy: { profiles: { p: {} } } } }, "k")).toBeNull();
  });

  it("gives the actuator source text on the live snapshot, and a dash when nothing requests it", () => {
    expect(requestLabel(SNAP_STATUS, "xe-b70-power/gt_min_mhz")).toBe("policy: B70 busy curve");
    expect(requestLabel(SNAP_STATUS, "cpu-power/pl1_w")).toBe("budget");
    expect(requestLabel(SNAP_STATUS, "cpu-power-mmio/mmio_pl4_w")).toBe("target");
    expect(requestLabel(SNAP_STATUS, "ec/pwm2")).toBe("—");
    expect(requestLabel(SNAP_STATUS, "amt/power_cmd")).toBe("—");
  });

  it("lists PCIE after SYS Fan 2, driven by ec/pwm4", () => {
    expect(fanRows(SNAP_LIST, SNAP_STATUS).map((r) => r.name)).toEqual(["CPU Fan", "SYS Fan 1", "SYS Fan 2", "PCIE", "B70", "Blackwell", "Ada"]);
    expect(fanRows(SNAP_LIST, SNAP_STATUS).find((r) => r.name === "PCIE")).toEqual({ name: "PCIE", rpm: "—", pwm: "255", drivenBy: "BIOS" });
  });

  it("fanRows skips a hidden fan", () => {
    const rows = fanRows(SNAP_LIST, { clients: { ui: { hide_fans: ["ec/pwm4"] } } });
    expect(rows.map((r) => r.name)).toEqual(["CPU Fan", "SYS Fan 1", "SYS Fan 2", "B70", "Blackwell", "Ada"]);
  });
});

describe("fanUi (status.clients.ui)", () => {
  it("parses a valid contract", () => {
    const ui = fanUi({ clients: { ui: { hide_fans: ["ec/pwm4"], fan_rpm: { "nvml-fan/ada_fan": { min: 1000, max: 8000 } } } } });
    expect([...ui.hidden]).toEqual(["ec/pwm4"]);
    expect(ui.rpmRange).toEqual({ "nvml-fan/ada_fan": { min: 1000, max: 8000 } });
  });

  it("ignores each malformed shape without throwing", () => {
    expect(fanUi({})).toEqual({ hidden: new Set(), rpmRange: {} });
    expect(fanUi({ clients: { ui: "x" } })).toEqual({ hidden: new Set(), rpmRange: {} });
    expect(fanUi({ clients: { ui: { hide_fans: "ec/pwm4" } } }).hidden.size).toBe(0);
    expect([...fanUi({ clients: { ui: { hide_fans: ["ec/pwm4", 3] } } }).hidden]).toEqual(["ec/pwm4"]);
    expect(fanUi({ clients: { ui: { fan_rpm: { "nvml-fan/ada_fan": "fast" } } } }).rpmRange).toEqual({});
    expect(fanUi({ clients: { ui: { fan_rpm: { "nvml-fan/ada_fan": { min: "x", max: Infinity } } } } }).rpmRange).toEqual({
      "nvml-fan/ada_fan": { min: null, max: null },
    });
  });
});

describe("fan driver labels for claims and outside services", () => {
  const claimed = { claims: { "xe-b70/fan": "xe-b70", "ec/pwm1": "ec" } };

  it("labels a claimed B70 fan with no request as boardctl: factory table", () => {
    expect(fanDriver({ ...claimed, requests: {} }, "xe-b70/fan")).toEqual({
      kind: "boardctl",
      label: "boardctl: factory table",
      input: null,
    });
  });

  it("labels a claimed key with no CLAIMED_IDLE entry as boardctl: no request", () => {
    const status = { claims: { "cpu-power/pl1_w": "cpu-power" }, requests: {} };
    expect(fanDriver(status, "cpu-power/pl1_w")).toEqual({ kind: "boardctl", label: "boardctl: no request", input: null });
  });

  it("names the service driving the Blackwell and Ada fans outside boardctl", () => {
    expect(fanDriver({ requests: {} }, "nvml-fan/blackwell_fan")).toEqual({
      kind: "outside",
      label: "outside boardctl: rtx-fan-curve.service",
      input: null,
    });
    expect(fanDriver({ requests: {} }, "nvml-fan/ada_fan").label).toBe("outside boardctl: ada-fan-curve.service");
  });

  it("labels an unclaimed non-ec key with no request as unclaimed", () => {
    expect(fanDriver({ requests: {} }, "xe-b70/fan")).toEqual({ kind: "unclaimed", label: "unclaimed", input: null });
  });

  it("keeps the BIOS label for an ec key with no request, even when it is claimed", () => {
    expect(fanDriver({ claims: { "ec/pwm1": "ec" }, requests: {} }, "ec/pwm1")).toEqual({ kind: "bios", label: "BIOS", input: null });
  });

  it("lets a claim win over the outside table when a key is in both", () => {
    const status = { claims: { "nvml-fan/ada_fan": "nvml-fan" }, requests: {} };
    expect(fanDriver(status, "nvml-fan/ada_fan")).toEqual({ kind: "boardctl", label: "boardctl: no request", input: null });
  });

  it("shows a boardctl driver in the Source column and a dash for bios, outside and unclaimed", () => {
    expect(requestLabel({ ...claimed, requests: {} }, "xe-b70/fan")).toBe("boardctl: factory table");
    expect(requestLabel({ requests: {} }, "nvml-fan/ada_fan")).toBe("—");
    expect(requestLabel({ requests: {} }, "xe-b70/fan")).toBe("—");
    expect(requestLabel({ requests: {} }, "ec/pwm2")).toBe("—");
  });
});
