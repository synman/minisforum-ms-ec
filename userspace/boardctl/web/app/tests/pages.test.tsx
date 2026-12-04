// @vitest-environment jsdom
// Component contracts with a stubbed fetch: P1 (preview and confirm), P4 (stale expect), P5 (malformed
// shapes never throw) and P6 (the plugin switch posts the previewed string).
import type { ReactElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import Fans from "@/components/views/Fans";
import Plugins from "@/components/views/Plugins";
import Power from "@/components/views/Power";
import Gpus from "@/components/views/Gpus";
import Cpu from "@/components/views/Cpu";
import Ecoflow from "@/components/views/Ecoflow";
import Journal from "@/components/views/Journal";
import History from "@/components/views/History";
import Alerts from "@/components/views/Alerts";
import Config from "@/components/views/Config";
import { pluginBody } from "@/lib/pages-model";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const CONFIG = {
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
const LIST = {
  readings: { "ec/pwm1": 120, "ec/temp_cpu": 61, "ec/fan_cpu": 1800 },
  actuators: { "ec/pwm1": { unit: "pwm", min: 0, max: 200, safe: 0, value: 120, floor: 0 } },
};
const STATUS = {
  plugins: { ec: { state: "off", error: null }, xe: { state: "running", error: null } },
  requests: { "ec/pwm1": { kind: "policy", value: 120 } },
  budget: { state: "ok", reason: "within budget", split: { "cpu-power/pl1_w": 100 } },
};

type Routes = Record<string, unknown>;

/** Serves the board routes; every /api/board/write call is recorded and answered with `writeReply`. */
function serve(routes: Routes, writes: string[], writeReply: unknown = { ok: true }) {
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

const ROUTES: Routes = { "/api/board/status": STATUS, "/api/board/list": LIST, "/api/board/config": CONFIG };

describe("P1: a curve is never sent without Preview and Confirm", () => {
  it("disables Save until a preview exists, then sends one config_put per Confirm", async () => {
    const writes: string[] = [];
    serve(ROUTES, writes);
    render(<Fans />);
    await screen.findByText(/ec\/pwm1 curve/);
    const save = screen.getByRole("button", { name: "Save curve" });
    expect((save as HTMLButtonElement).disabled).toBe(true);

    const point = screen.getByRole("slider", { name: "point 1" });
    fireEvent.keyDown(point, { key: "ArrowUp" });
    fireEvent.click(screen.getByRole("button", { name: "Preview changes" }));
    fireEvent.click(await screen.findByRole("button", { name: "Save curve" }));
    const confirm = await screen.findByRole("button", { name: "Confirm" });
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    await waitFor(() => expect(writes.length).toBe(1));

    // A confirmed save clears its preview, so Save stays disabled and a second Confirm has nothing to send.
    await waitFor(() => expect((screen.getByRole("button", { name: "Save curve" }) as HTMLButtonElement).disabled).toBe(true));
    const body = JSON.parse(writes[0]);
    expect(body.op).toBe("config_put");
    expect(body.expect).toBe("sig-1");
    expect(body.doc.clients.policy.profiles.quiet["ec/pwm1"].points[1]).toEqual([60, 121]);
  });

  it("drops a preview when its curve is edited, so Save never sends points that were not previewed", async () => {
    const writes: string[] = [];
    serve(ROUTES, writes);
    render(<Fans />);
    await screen.findByText(/ec\/pwm1 curve/);
    const point = screen.getByRole("slider", { name: "point 1" });
    fireEvent.keyDown(point, { key: "ArrowUp" });
    fireEvent.click(screen.getByRole("button", { name: "Preview changes" }));
    await waitFor(() => expect((screen.getByRole("button", { name: "Save curve" }) as HTMLButtonElement).disabled).toBe(false));
    fireEvent.keyDown(point, { key: "ArrowUp" });
    await waitFor(() => expect((screen.getByRole("button", { name: "Save curve" }) as HTMLButtonElement).disabled).toBe(true));
    expect(writes.length).toBe(0);
  });
});

describe("P3: a curve outside the actuator's range never previews", () => {
  it("refuses Preview when a list refresh narrowed the range below a point", async () => {
    const writes: string[] = [];
    const narrowed = { ...LIST, actuators: { "ec/pwm1": { ...LIST.actuators["ec/pwm1"], max: 100 } } };
    serve({ ...ROUTES, "/api/board/list": narrowed }, writes);
    render(<Fans />);
    await screen.findByText(/ec\/pwm1 curve/);
    fireEvent.click(screen.getByRole("button", { name: "Preview changes" }));
    await screen.findByText(/y is outside the actuator's range/);
    expect((screen.getByRole("button", { name: "Save curve" }) as HTMLButtonElement).disabled).toBe(true);
    expect(writes.length).toBe(0);
  });
});

describe("config is read once, then only on Reload", () => {
  it("Config fetches on mount and again only when Reload is pressed", async () => {
    const fn = serve(ROUTES, []);
    render(<Config />);
    await screen.findByText(/"budget_w": 400/);
    await new Promise((r) => setTimeout(r, 2300));
    const reads = () => fn.mock.calls.filter((c) => String(c[0]) === "/api/board/config").length;
    expect(reads()).toBe(1);
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    await waitFor(() => expect(reads()).toBe(2));
  });
});

describe("P4: a stale expect reloads and never resends", () => {
  it("shows the changed-config notice and sends nothing more", async () => {
    const writes: string[] = [];
    const fn = serve(ROUTES, writes, { ok: false, error: "the config entry changed since it was read; nothing was written, read it again" });
    render(<Fans />);
    await screen.findByText(/ec\/pwm1 curve/);
    fireEvent.keyDown(screen.getByRole("slider", { name: "point 0" }), { key: "ArrowUp" });
    fireEvent.click(screen.getByRole("button", { name: "Preview changes" }));
    fireEvent.click(await screen.findByRole("button", { name: "Save curve" }));
    const reads = () => fn.mock.calls.filter((c) => String(c[0]) === "/api/board/config").length;
    const before = reads();
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    await screen.findByText(/The config changed since it was read/);
    expect(reads()).toBeGreaterThan(before);
    await new Promise((r) => setTimeout(r, 2300));
    expect(writes.length).toBe(1);
  });
});

describe("P6: a plugin switch posts exactly the previewed object", () => {
  it("posts the same string the dialog showed", async () => {
    const writes: string[] = [];
    serve(ROUTES, writes);
    render(<Plugins />);
    fireEvent.click(await screen.findByRole("button", { name: "Turn on" }));
    const previewed = (await screen.findByText(pluginBody("ec", true))).textContent;
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(writes.length).toBe(1));
    expect(writes[0]).toBe(previewed);
    expect(writes[0]).toBe(pluginBody("ec", true));
  });
});

const MALFORMED: unknown[] = [
  null,
  [],
  "x",
  0,
  { ok: false },
  { plugins: { a: null }, budget: { split: [1, 2] } },
  { readings: "x", actuators: { k: null }, requests: [] },
  { doc: 3, expect: 4 },
  { doc: { clients: { policy: { profile: "q", profiles: { q: { "ec/pwm1": { points: "bad" } } } } } }, expect: "e" },
  { doc: { clients: { alerts: [1, 2] } }, readings: { "ec/temp_cpu": "hot" }, journal: "x" },
];

const VIEWS: [string, () => ReactElement][] = [
  ["Power", () => <Power />],
  ["Fans", () => <Fans />],
  ["GPUs", () => <Gpus />],
  ["CPU", () => <Cpu />],
  ["EcoFlow", () => <Ecoflow />],
  ["Plugins", () => <Plugins />],
  ["Journal", () => <Journal />],
  ["History", () => <History />],
  ["Alerts", () => <Alerts />],
  ["Config", () => <Config />],
];

describe("P5: every page renders for 10 malformed shapes without throwing", () => {
  for (const [name, view] of VIEWS) {
    it(`${name} survives every malformed shape`, async () => {
      for (const shape of MALFORMED) {
        const everywhere = Object.fromEntries(Object.keys(ROUTES).map((k) => [k, shape]));
        serve(everywhere, []);
        const { unmount } = render(view());
        await new Promise((r) => setTimeout(r, 15));
        unmount();
      }
    });
  }
});

describe("Set opens the dialog from each view that lists actuators", () => {
  const act = { unit: "W", min: 1, max: 200, safe: 1, value: 100, floor: 90 };
  const cases: [string, () => ReactElement, string][] = [
    ["CPU", () => <Cpu />, "cpu-power/pl1_w"],
    ["EcoFlow", () => <Ecoflow />, "ecoflow/ac_charge_w"],
    ["GPUs", () => <Gpus />, "nvml-gpu/blackwell_power_limit_w"],
    ["GPUs offsets", () => <Gpus />, "nvml-gpu/blackwell_core_offset_mhz"],
  ];
  for (const [name, view, key] of cases) {
    it(`${name}: Set opens the dialog for ${key}`, async () => {
      serve({ ...ROUTES, "/api/board/list": { readings: {}, actuators: { [key]: act } } }, []);
      render(view());
      fireEvent.click((await screen.findAllByRole("button", { name: "Set" }))[0]);
      expect(await screen.findByText(`Set ${key}`)).toBeTruthy();
    });
  }
});

describe("Power: each split bar is draw over limit, and the budget share is limits over budget_w", () => {
  it("draws one bar at 25% for 50 W of 200 W, none for a 0 W limit, and reads 50% of budget", async () => {
    serve(
      {
        ...ROUTES,
        "/api/board/status": {
          ...STATUS,
          budget: { state: "ok", reason: "within budget", split: { "nvml-gpu/blackwell_power_limit_w": 200, "nvml-gpu/ada_power_limit_w": 0 } },
        },
        "/api/board/list": { readings: { "nvml-gpu/blackwell_power_draw_w": 50, "nvml-gpu/ada_power_draw_w": 10 }, actuators: {} },
      },
      [],
    );
    render(<Power />);
    expect(await screen.findByText(/\(50% of budget\)/)).toBeTruthy();
    const bars = await screen.findAllByRole("progressbar");
    expect(bars).toHaveLength(1);
    expect(bars[0].getAttribute("aria-valuenow")).toBe("25");
  });
});
