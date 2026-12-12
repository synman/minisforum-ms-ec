import { vi } from "vitest";

export const CONFIG = {
  doc: {
    budget_w: 400,
    clients: {
      alerts: { hot: { above: 90 } },
      policy: {
        profile: "quiet",
        profiles: { quiet: { "ec/pwm1": { input: "ec/temp_cpu", points: [[30, 40], [60, 120], [90, 200]], hysteresis: 3 } } },
      },
    },
  },
  expect: "sig-1",
};
export const LIST = {
  readings: { "ec/pwm1": 120, "ec/temp_cpu": 61, "ec/fan_cpu": 1800 },
  actuators: { "ec/pwm1": { unit: "pwm", min: 0, max: 200, safe: 0, value: 120, floor: 0 } },
};
export const STATUS = {
  plugins: { ec: { state: "off", error: null }, xe: { state: "running", error: null } },
  requests: { "ec/pwm1": { kind: "policy", value: 120 } },
  budget: { state: "ok", reason: "within budget", split: { "cpu-power/pl1_w": 100 } },
};

export type Routes = Record<string, unknown>;

/** Serves the board routes; every /api/board/write call is recorded and answered with `writeReply`. */
export function serve(routes: Routes, writes: string[], writeReply: unknown = { ok: true }) {
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url === "/api/board/write") {
      writes.push(String(init?.body));
      return new Response(JSON.stringify(writeReply), { status: 200 });
    }
    return new Response(JSON.stringify(routes[url] ?? {}), { status: 200 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

export const ROUTES: Routes = { "/api/board/status": STATUS, "/api/board/list": LIST, "/api/board/config": CONFIG };

const STALE_REPLY = { ok: false, error: "the config entry changed since it was read; nothing was written, read it again" };

/**
 * Like serve, but the config route answers like the daemon: a config_put whose expect matches replaces the doc and
 * moves the signature to sig-2, sig-3 ...; one whose expect is stale is refused and changes nothing.
 */
export function serveDaemon(routes: Routes, writes: string[]) {
  let config = routes["/api/board/config"] as { doc: unknown; expect: string };
  let n = 1;
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url === "/api/board/write") {
      writes.push(String(init?.body));
      const body = JSON.parse(String(init?.body)) as { op?: string; doc?: unknown; expect?: string };
      if (body.op === "config_put") {
        if (body.expect !== config.expect) return new Response(JSON.stringify(STALE_REPLY), { status: 200 });
        n += 1;
        config = { doc: body.doc, expect: `sig-${n}` };
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    }
    if (url === "/api/board/config") return new Response(JSON.stringify(config), { status: 200 });
    return new Response(JSON.stringify(routes[url] ?? {}), { status: 200 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}
