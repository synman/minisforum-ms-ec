// @vitest-environment jsdom
// The History page and its route: the route checks the session and forwards POST /history unchanged; the page
// posts the fourteen keys, charts gaps as null, and keeps the last good rows when a fetch fails.
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { FakeBridge } from "./helpers";
import { SESSION_COOKIE, signSession } from "@/lib/session";
import { POST as historyRoute } from "@/app/api/history/route";
import History from "@/components/views/History";

// The chart is replaced by a probe that exposes its x values and series, so the tests assert exact data.
vi.mock("@mui/x-charts/LineChart", () => ({
  LineChart: (p: { xAxis: { data: number[] }[]; series: { label: string; data: (number | null)[] }[] }) => (
    <div data-testid="line" data-x={JSON.stringify(p.xAxis[0].data)} data-series={JSON.stringify(p.series)} />
  ),
}));

const KEYS = [
  "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4",
  "nvml-fan/blackwell_temp",
  "nvml-fan/ada_temp",
  "hwmon-ro/nvme.nvme0.temp1",
  "ec/temp_board2",
  "nvml-gpu/blackwell_power_draw_w",
  "nvml-gpu/ada_power_draw_w",
  "cpu/rapl.package-0.power_w",
  "xe-b70-power/power_draw_w",
  "ec/fan_cpu",
  "ec/fan_sys1",
  "ec/fan_sys2",
  "xe-b70/fan_rpm",
  "nvml-fan/blackwell_fan",
  "nvml-fan/ada_fan",
];
const NOW_MS = Date.UTC(2026, 11, 6, 15, 0, 0);
const NOW_S = NOW_MS / 1000;
const FULL_ROW = (t: number) => ({ t, r: Object.fromEntries(KEYS.map((k, i) => [k, 10 + i])) });

const bridge = new FakeBridge();
beforeAll(async () => {
  await bridge.start();
});
afterAll(async () => {
  await bridge.stop();
});

const realFetch = globalThis.fetch;
let reply: [number, unknown] = [200, { ok: true, rows: [] }];
let posts: { url: string; body: { keys: string[]; since: number; limit: number } }[] = [];

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW_MS);
  reply = [200, { ok: true, rows: [] }];
  posts = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      // The route's own bridge call goes through the real fetch; only the page's /api/history calls are answered here.
      if (!url.startsWith("/api/history")) return realFetch(url, init);
      posts.push({ url, body: JSON.parse(String(init.body)) });
      return new Response(JSON.stringify(reply[1]), { status: reply[0] });
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const url = "https://board.shellware.com/api/history";
const post = (body: string, cookie?: string) =>
  new Request(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...(cookie ? { cookie } : {}) },
    body,
  });
const cookie = `${SESSION_COOKIE}=${signSession("shell")}`;

describe("POST /api/history route", () => {
  it("answers 401 without a session and never reaches the bridge", async () => {
    const before = bridge.calls.length;
    const res = await historyRoute(post(JSON.stringify({ keys: ["ec/temp_board2"] })));
    expect(res.status).toBe(401);
    expect(await res.json()).toEqual({ ok: false, error: "unauthorized" });
    expect(bridge.calls.length).toBe(before);
  });

  it("answers 400 for a body that is not a JSON object", async () => {
    const before = bridge.calls.length;
    expect((await historyRoute(post("[1,2]", cookie))).status).toBe(400);
    expect((await historyRoute(post("not json", cookie))).status).toBe(400);
    expect(bridge.calls.length).toBe(before);
  });

  it("forwards the body unchanged to POST /history and returns the bridge's status and body", async () => {
    const body = { keys: ["ec/temp_board2"], since: 5, limit: 9 };
    bridge.historyReply = [200, { ok: true, rows: [{ t: 7, r: { "ec/temp_board2": 40 } }] }];
    const res = await historyRoute(post(JSON.stringify(body), cookie));
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true, rows: [{ t: 7, r: { "ec/temp_board2": 40 } }] });
    const sent = bridge.calls.filter((c) => c.path === "/history").at(-1);
    expect(sent).toMatchObject({ method: "POST", authorized: true, body });
  });

  it("passes the bridge's 400 through", async () => {
    bridge.historyReply = [400, { ok: false, error: "limit must be an integer from 1 to 5000" }];
    const res = await historyRoute(post(JSON.stringify({ keys: ["ec/temp_board2"], limit: 0 }), cookie));
    expect(res.status).toBe(400);
    expect(await res.json()).toEqual({ ok: false, error: "limit must be an integer from 1 to 5000" });
    bridge.historyReply = [200, { ok: true, rows: [] }];
  });
});

describe("History page", () => {
  it("posts the fifteen keys, limit 5000 and since = now - 1 h, then now - 6 h after the 6 h chip", async () => {
    render(<History />);
    await waitFor(() => expect(posts.length).toBe(1));
    expect(posts[0].url).toBe("/api/history");
    expect(posts[0].body.keys).toEqual(KEYS);
    expect(posts[0].body.keys).toHaveLength(15);
    expect(posts[0].body.limit).toBe(5000);
    expect(posts[0].body.since).toBe(NOW_S - 3600);
    fireEvent.click(screen.getByRole("button", { name: "6 h" }));
    await waitFor(() => expect(posts.length).toBe(2));
    expect(posts[1].body.since).toBe(NOW_S - 21600);
  });

  it("charts a row missing a key as null, not 0", async () => {
    const missing = { t: NOW_S - 10, r: Object.fromEntries(KEYS.filter((k) => k !== "nvml-fan/ada_temp").map((k) => [k, 33])) };
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 20), missing] }];
    render(<History />);
    const [temps] = await screen.findAllByTestId("line");
    const series = JSON.parse(temps.getAttribute("data-series") ?? "[]") as { label: string; data: (number | null)[] }[];
    const ada = series.find((s) => s.label === "Ada");
    expect(ada?.data).toEqual([12, null]);
    expect(JSON.parse(temps.getAttribute("data-x") ?? "[]")).toEqual([NOW_S - 20, NOW_S - 10]);
  });

  it("charts the fan rpm and GPU fan duty series with their exact labels and data, a missing key as null", async () => {
    const missing = { t: NOW_S - 10, r: Object.fromEntries(KEYS.filter((k) => k !== "nvml-fan/ada_fan").map((k) => [k, 33])) };
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 20), missing] }];
    render(<History />);
    const [, , rpm, duty] = await screen.findAllByTestId("line");
    const series = (el: Element) => JSON.parse(el.getAttribute("data-series") ?? "[]") as { label: string; data: (number | null)[] }[];
    expect(series(rpm)).toEqual([
      { label: "CPU Fan", data: [19, 33] },
      { label: "SYS Fan 1", data: [20, 33] },
      { label: "SYS Fan 2", data: [21, 33] },
      { label: "B70", data: [22, 33] },
    ]);
    expect(series(duty)).toEqual([
      { label: "Blackwell", data: [23, 33] },
      { label: "Ada", data: [24, null] },
    ]);
    expect(screen.getByText("Fan speed rpm")).toBeTruthy();
    expect(screen.getByText("GPU fan duty %")).toBeTruthy();
  });

  it("charts the B70 draw as the last Power series, a missing key as null", async () => {
    const missing = { t: NOW_S - 10, r: Object.fromEntries(KEYS.filter((k) => k !== "xe-b70-power/power_draw_w").map((k) => [k, 33])) };
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 20), missing] }];
    render(<History />);
    const [, power] = await screen.findAllByTestId("line");
    const series = JSON.parse(power.getAttribute("data-series") ?? "[]") as { label: string; data: (number | null)[] }[];
    expect(series.at(-1)).toEqual({ label: "B70", data: [18, null] });
  });

  it("captions a fresh reply with its row count and newest time in EST, and an empty reply as no rows", async () => {
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 30), FULL_ROW(NOW_S - 20), FULL_ROW(NOW_S - 10)] }];
    const { unmount } = render(<History />);
    expect(await screen.findByText("3 rows · newest 09:59:50 EST")).toBeTruthy();
    expect(screen.queryByText("the history recorder may not be running")).toBeNull();
    unmount();

    reply = [200, { ok: true, rows: [] }];
    render(<History />);
    expect(await screen.findByText("no rows in this window")).toBeTruthy();
  });

  it("warns that the recorder may not be running when the newest row is 6 minutes old", async () => {
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 360)] }];
    render(<History />);
    expect(await screen.findByText("the history recorder may not be running")).toBeTruthy();
  });

  it("shows history unavailable on a 502 and keeps the previous rows charted", async () => {
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 30), FULL_ROW(NOW_S - 20), FULL_ROW(NOW_S - 10)] }];
    render(<History />);
    expect(await screen.findByText("3 rows · newest 09:59:50 EST")).toBeTruthy();
    reply = [502, { ok: false, error: "bridge unreachable" }];
    fireEvent.click(screen.getByRole("button", { name: "6 h" }));
    expect(await screen.findByText("history unavailable: bridge unreachable")).toBeTruthy();
    expect(screen.getByText("3 rows · newest 09:59:50 EST")).toBeTruthy();
    const [temps] = screen.getAllByTestId("line");
    expect(JSON.parse(temps.getAttribute("data-x") ?? "[]")).toHaveLength(3);
  });

  it("labels a July newest row EDT, from the formatter's zone name", async () => {
    const JULY_MS = Date.UTC(2026, 6, 6, 15, 0, 0);
    const JULY_S = JULY_MS / 1000;
    vi.setSystemTime(JULY_MS);
    reply = [200, { ok: true, rows: [FULL_ROW(JULY_S - 30), FULL_ROW(JULY_S - 20), FULL_ROW(JULY_S - 10)] }];
    render(<History />);
    expect(await screen.findByText("3 rows · newest 10:59:50 EDT")).toBeTruthy();
  });

  it("sends a 401 to sign-in and shows no history unavailable", async () => {
    const assign = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign });
    reply = [401, { ok: false, error: "unauthorized" }];
    render(<History />);
    await waitFor(() => expect(assign).toHaveBeenCalledWith("/signin"));
    expect(screen.queryByText(/history unavailable/)).toBeNull();
  });
});
