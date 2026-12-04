import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { DAEMON_OPS, FakeBridge, WRITE_OPS } from "./helpers";
import { GET as status } from "@/app/api/board/status/route";
import { GET as list } from "@/app/api/board/list/route";
import { POST as write } from "@/app/api/board/write/route";
import { signSession, SESSION_COOKIE } from "@/lib/session";
import { overview, splitRows, stockText, boardDrawW, actuatorRows } from "@/lib/board-model";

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

  it("only the seven daemon ops and only the four write ops ever reach the bridge", async () => {
    expect(DAEMON_OPS).toHaveLength(7);
    expect(WRITE_OPS).toHaveLength(4);
    for (const call of bridge.daemonCalls) {
      expect(DAEMON_OPS).toContain(call.op);
    }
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

  it("derives split draws from the readings contract", () => {
    const status = { budget: { state: "on", split: { Blackwell: 110, Ada: 80, "CPU PL1": 100 } } };
    const list = {
      readings: {
        "nvml-gpu/blackwell_power_draw_w": 96,
        "nvml-gpu/ada_power_draw_w": 62,
        "cpu/rapl.package0.power_w": 40,
        "cpu/rapl.package1.power_w": 31,
      },
    };
    const rows = splitRows(status, list);
    expect(rows.find((r) => r.key === "Blackwell")).toEqual({ key: "Blackwell", limit: 110, draw: 96 });
    expect(rows.find((r) => r.key === "Ada")?.draw).toBe(62);
    expect(rows.find((r) => r.key === "CPU PL1")?.draw).toBe(71);
    expect(boardDrawW(list)).toBe(96 + 62 + 40 + 31);
    expect(boardDrawW({})).toBeNull();
  });
});
