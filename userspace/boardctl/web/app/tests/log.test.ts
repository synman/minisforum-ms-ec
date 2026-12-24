import { mkdtempSync, readdirSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { FakeAuthenticator, FakeBridge } from "./helpers";
import { POST as loginOptions } from "@/app/api/auth/login/options/route";
import { POST as loginVerify } from "@/app/api/auth/login/verify/route";
import { POST as registerOptions } from "@/app/api/auth/register/options/route";
import { POST as registerVerify } from "@/app/api/auth/register/verify/route";
import { GET as status } from "@/app/api/board/status/route";
import { POST as write } from "@/app/api/board/write/route";
import { onRequestError } from "@/instrumentation";
import { bridgeCall } from "@/lib/bridge";
import { checkSwitch, errorType, logger, RAISED_MS, resetLog } from "@/lib/log";
import { resetAuthPace } from "@/lib/pace";
import { logged } from "@/lib/route";
import { SESSION_COOKIE, signSession } from "@/lib/session";

const dir = mkdtempSync(join(tmpdir(), "boardctl-web-log-"));
const file = join(dir, "log-switch");
const log = logger("probe");
const bridge = new FakeBridge();
let lines: string[] = [];

const said = (text: string) => lines.filter((l) => l.includes(text));
const flip = (text: string, writtenAt = Date.now()) => {
  writeFileSync(file, text);
  utimesSync(file, writtenAt / 1000, writtenAt / 1000);
};
const post = (body: unknown) =>
  new Request("https://board.shellware.com/x", { method: "POST", body: typeof body === "string" ? body : JSON.stringify(body) });
const signedIn = (init: RequestInit = {}) =>
  new Request("https://board.shellware.com/api/board/x?q=in-the-url", {
    ...init, headers: { cookie: `${SESSION_COOKIE}=${signSession("shell")}` },
  });

beforeAll(async () => {
  process.env.BOARDCTL_WEB_LOG_SWITCH = file;
  await bridge.start();
});

afterAll(async () => {
  await bridge.stop();
  delete process.env.BOARDCTL_WEB_LOG_SWITCH;
  rmSync(dir, { recursive: true });
});

beforeEach(() => {
  resetLog();
  resetAuthPace();
  lines = [];
  vi.spyOn(process.stderr, "write").mockImplementation((chunk) => (lines.push(String(chunk)), true));
});

afterEach(() => {
  vi.restoreAllMocks();
  rmSync(file, { force: true });
  delete process.env.BOARDCTL_WEB_LOG_LEVEL;
});

describe("the level", () => {
  it("is INFO at start, or what BOARDCTL_WEB_LOG_LEVEL allows", () => {
    log.debug("quiet");
    log.info("plain", { n: 1, words: "two words\nnext" });
    expect(lines).toHaveLength(1);
    expect(lines[0]).toMatch(/^\S+Z INFO boardctl_web\.probe pid=\d+ plain n=1 words="two words\\nnext"\n$/);
    process.env.BOARDCTL_WEB_LOG_LEVEL = "WARNING";
    log.info("hidden");
    process.env.BOARDCTL_WEB_LOG_LEVEL = "ERROR";
    log.info("not allowed, so INFO");
    expect(said("hidden")).toHaveLength(0);
    expect(said("not allowed")).toHaveLength(1);
  });

  it("follows the file live, both ways, and says so at WARNING", () => {
    const now = Date.now();
    checkSwitch(now, true);
    flip("# why\nDEBUG\n", now);
    checkSwitch(now + 2000);
    log.debug("loud");
    rmSync(file);
    checkSwitch(now + 4000, true);
    log.debug("quiet again");
    expect(said("loud")).toHaveLength(1);
    expect(said("quiet again")).toHaveLength(0);
    expect(said("WARNING boardctl_web.log").filter((l) => l.includes("level changed"))).toHaveLength(2);
  });

  it("looks at the file once a second at most", () => {
    const now = Date.now();
    checkSwitch(now, true);
    flip("DEBUG", now);
    checkSwitch(now + 999);
    expect(said("level changed")).toHaveLength(0);
    checkSwitch(now + 1000);
    expect(said("level changed")).toHaveLength(1);
  });

  it("ends a raised level an hour after the file was written, or at until=", () => {
    const now = Date.now();
    flip("DEBUG", now);
    checkSwitch(now, true);
    checkSwitch(now + RAISED_MS - 1000, true);
    expect(said("why=expired")).toHaveLength(0);
    checkSwitch(now + RAISED_MS + 1000, true);
    expect(said("why=expired")).toHaveLength(1);
    // A process that starts after the end does not apply it again.
    resetLog();
    lines = [];
    checkSwitch(now + RAISED_MS + 2000, true);
    expect(said("stale line ignored")).toHaveLength(1);
    expect(said("level changed")).toHaveLength(0);
    resetLog();
    flip("DEBUG until=2031-01-05T18:00", now);
    checkSwitch(now, true);
    expect(said("until=2031-01-05T18:00:00.000Z")).toHaveLength(1);
  });

  it("does not let a file stamped later than now hold a level longer", () => {
    const now = Date.now();
    flip("DEBUG", now + 10 * RAISED_MS);
    checkSwitch(now, true);
    checkSwitch(now + RAISED_MS + 1, true);
    expect(said("why=expired")).toHaveLength(1);
  });

  it("refuses a line it cannot read, keeps the level in force and never repeats the line's text", () => {
    const now = Date.now();
    flip("DEBUG", now);
    checkSwitch(now, true);
    for (const bad of ["ERROR", "CRITICAL", "LOUD", "INFO other words", "DEBUG until=tomorrow"]) {
      resetLog();
      lines = [];
      flip(bad, now);
      checkSwitch(now, true);
      expect(said("log switch refused"), bad).toHaveLength(1);
      expect(lines.join("")).not.toMatch(/LOUD|tomorrow|other words|CRITICAL/);
    }
    resetLog();
    flip("DEBUG", now);
    checkSwitch(now, true);
    flip("NONSENSE", now + 5);
    checkSwitch(now + 10, true);
    log.debug("still loud");
    expect(said("still loud")).toHaveLength(1);
  });

  it("cannot hide a WARNING", () => {
    flip("WARNING");
    log.info("hidden");
    log.warning("shown");
    expect(said("hidden")).toHaveLength(0);
    expect(said("shown")).toHaveLength(1);
  });

  it("says once that the file cannot be read, and goes on", () => {
    process.env.BOARDCTL_WEB_LOG_SWITCH = dir; // a folder: it can be looked up, never read
    try {
      checkSwitch(1, true);
      checkSwitch(2, true);
      log.info("work goes on");
    } finally {
      process.env.BOARDCTL_WEB_LOG_SWITCH = file;
    }
    expect(said("log switch read failed error=Error:EISDIR")).toHaveLength(1);
    expect(said("work goes on")).toHaveLength(1);
  });
});

describe("what is logged", () => {
  it("wraps every API route under its own path", () => {
    const root = join(__dirname, "..", "app", "api");
    const walk = (at: string): string[] =>
      readdirSync(at).flatMap((n) => (statSync(join(at, n)).isDirectory() ? walk(join(at, n)) : [join(at, n)]));
    const routes = walk(root).filter((f) => f.endsWith("route.ts"));
    expect(routes).toHaveLength(16);
    for (const f of routes) {
      const src = readFileSync(f, "utf8");
      const name = `/api${f.slice(root.length, -"/route.ts".length)}`;
      expect(src.match(/^export /gm), f).toHaveLength(1);
      expect(src, f).toMatch(new RegExp(`^export const (GET|POST) = logged\\("${name}", `, "m"));
      expect(src, f).not.toContain("request.json(");
    }
  });

  it("says a polled failure once, at DEBUG after that, and says when it ends", async () => {
    for (let i = 0; i < 3; i += 1) await status(new Request("https://board.shellware.com/api/board/status"));
    expect(said("INFO boardctl_web.route")).toHaveLength(1);

    const url = process.env.BRIDGE_URL;
    process.env.BRIDGE_URL = "http://127.0.0.1:1";
    try {
      for (let i = 0; i < 3; i += 1) expect((await status(signedIn())).status).toBe(502);
    } finally {
      process.env.BRIDGE_URL = url;
    }
    expect(said("WARNING boardctl_web.bridge")).toHaveLength(1);
    expect(said("WARNING boardctl_web.route")).toHaveLength(1);
    for (let i = 0; i < 3; i += 1) expect((await status(signedIn())).status).toBe(200);
    expect(said("INFO boardctl_web.bridge").filter((l) => l.includes("bridge answers"))).toHaveLength(1);
  });

  it("says once that the bridge token cannot be read, without its path or value", async () => {
    const path = process.env.BRIDGE_TOKEN_FILE;
    process.env.BRIDGE_TOKEN_FILE = join(dir, "absent");
    try {
      await bridgeCall("/config");
      await bridgeCall("/config");
    } finally {
      process.env.BRIDGE_TOKEN_FILE = path;
    }
    expect(said("bridge token unreadable path=/config error=Error:ENOENT")).toHaveLength(1);
    expect(lines.join("")).not.toContain("absent");
  });

  it("logs a throwing handler and an uncaught page error by type only", async () => {
    const boom = logged("/api/boom", async (): Promise<Response> => {
      throw new TypeError("private text");
    });
    await expect(boom()).rejects.toThrow("private text");
    expect(said("ERROR boardctl_web.route").filter((l) => l.includes("route=/api/boom error=TypeError"))).toHaveLength(1);

    process.env.NEXT_RUNTIME = "nodejs";
    try {
      await onRequestError(new RangeError("private text"), { path: "/enroll?t=private", method: "GET", headers: {} }, {
        routerKind: "App Router", routePath: "/enroll", routeType: "render", renderSource: "react-server-components",
        revalidateReason: undefined,
      });
    } finally {
      delete process.env.NEXT_RUNTIME;
    }
    expect(said("uncaught error route=/enroll error=RangeError")).toHaveLength(1);
    expect(lines.join("")).not.toContain("private");
    expect(errorType("text")).toBe("string");
  });

  it("holds no token, credential, challenge, cookie, url or body, even at DEBUG", async () => {
    flip("DEBUG");
    const device = new FakeAuthenticator();
    const link = bridge.mint();
    const reg = (await (await registerOptions(post({ t: link }))).json()) as { challenge: string };
    const enrolled = device.register(reg.challenge);
    expect((await registerVerify(post({ t: link, response: enrolled }))).status).toBe(200);
    const auth = (await (await loginOptions()).json()) as { challenge: string };
    const bad = await loginVerify(post({ response: device.assert(auth.challenge, { wrongKey: true }) }));
    expect(bad.status).toBe(401);
    const again = (await (await loginOptions()).json()) as { challenge: string };
    const good = await loginVerify(post({ response: device.assert(again.challenge) }));
    expect(good.status).toBe(200);
    await loginVerify(post("body-not-json"));
    await write(signedIn({ method: "POST", body: JSON.stringify({ op: "set", key: "some/key", reason: "why-text" }) }));

    const all = lines.join("");
    for (const line of ["credential enrolled", "sign-in refused", "signed in", "body is not JSON", "board write op=set status=200", "bridge call path=/api"]) {
      expect(all, line).toContain(line);
    }
    const cookie = /boardctl_session=([^;]+)/.exec(good.headers.get("set-cookie") ?? "")?.[1] ?? "";
    expect(cookie).not.toBe("");
    for (const secret of [bridge.token, link, reg.challenge, auth.challenge, again.challenge, enrolled.id, cookie,
      "body-not-json", "some/key", "why-text", "in-the-url"]) {
      expect(all.includes(secret)).toBe(false);
    }
  });
});
