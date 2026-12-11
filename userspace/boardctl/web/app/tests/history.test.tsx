// @vitest-environment jsdom
// The History page and its route: the route checks the session and forwards POST /history unchanged; the page
// posts the 29 keys, charts gaps as null, and keeps the last good rows when a fetch fails.
import type { ReactNode } from "react";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { FakeBridge } from "./helpers";
import { SESSION_COOKIE, signSession } from "@/lib/session";
import { POST as historyRoute } from "@/app/api/history/route";
import { HISTORY_KEYS } from "@/lib/history-model";
import { COLOR, ENTITY } from "@/lib/tokens";
import History from "@/components/views/History";

// The chart is replaced by a probe that exposes its x values and series, so the tests assert exact data.
vi.mock("@mui/x-charts/LineChart", () => ({
  LineChart: (p: {
    xAxis: { data: number[]; min?: number; max?: number }[];
    yAxis?: { min?: number; max?: number }[];
    highlightedAxis?: unknown[];
    onHighlightedAxisChange?: (items: { axisId: string; dataIndex: number }[]) => void;
    series: { label: string; data: (number | null)[]; color: string }[];
    children?: ReactNode;
  }) => (
    <div
      data-testid="line"
      data-x={JSON.stringify(p.xAxis[0].data)}
      data-series={JSON.stringify(p.series.map((s) => ({ label: s.label, data: s.data })))}
      data-colors={JSON.stringify(p.series.map((s) => s.color))}
      data-ymin={p.yAxis?.[0]?.min ?? ""}
      data-ymax={p.yAxis?.[0]?.max ?? ""}
      data-xmin={p.xAxis[0].min ?? ""}
      data-xmax={p.xAxis[0].max ?? ""}
      data-highlight={JSON.stringify(p.highlightedAxis ?? [])}
    >
      <button type="button" data-testid="hover" onClick={() => p.onHighlightedAxisChange?.([{ axisId: "t", dataIndex: 0 }])} />
      {p.children}
    </div>
  ),
}));

// This file's own probe also exposes the line's colour, so a band's colour is asserted.
vi.mock("@mui/x-charts/ChartsReferenceLine", () => ({
  ChartsReferenceLine: (p: { y?: number; label?: string; lineStyle?: { stroke?: string } }) => (
    <span data-testid="refline" data-label={p.label ?? ""} data-color={p.lineStyle?.stroke ?? ""} />
  ),
}));

const NOW_MS = Date.UTC(2026, 11, 6, 15, 0, 0);
const NOW_S = NOW_MS / 1000;
const FULL_ROW = (t: number) => ({ t, r: Object.fromEntries(HISTORY_KEYS.map((k, i) => [k, 10 + i])) });
const seriesOf = (el: Element) => JSON.parse(el.getAttribute("data-series") ?? "[]") as { label: string; data: (number | null)[] }[];

const bridge = new FakeBridge();
beforeAll(async () => {
  await bridge.start();
});
afterAll(async () => {
  await bridge.stop();
});

const realFetch = globalThis.fetch;
let reply: [number, unknown] = [200, { ok: true, rows: [] }];
let statusBody: unknown = {};
let posts: { url: string; body: { keys: string[]; since: number; limit: number } }[] = [];

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW_MS);
  reply = [200, { ok: true, rows: [] }];
  statusBody = {};
  posts = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      // The route's own bridge call goes through the real fetch; only the page's /api/history calls are answered here.
      if (url === "/api/board/status") return new Response(JSON.stringify(statusBody), { status: 200 });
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
  it("posts the 27 keys, limit 5000 and since = now - 1 h, then now - 6 h after the 6 h button", async () => {
    render(<History />);
    await waitFor(() => expect(posts.length).toBe(1));
    expect(posts[0].url).toBe("/api/history");
    expect(posts[0].body.keys).toEqual(HISTORY_KEYS);
    expect(posts[0].body.keys).toHaveLength(29);
    expect(posts[0].body.limit).toBe(5000);
    expect(posts[0].body.since).toBe(NOW_S - 3600);
    fireEvent.click(screen.getByRole("button", { name: "6 h" }));
    await waitFor(() => expect(posts.length).toBe(2));
    expect(posts[1].body.since).toBe(NOW_S - 21600);
  });

  it("the range selector offers 15 m, 1 h, 6 h and 12 h, and 15 m posts since = now - 900", async () => {
    render(<History />);
    for (const name of ["15 m", "1 h", "6 h", "12 h"]) expect(screen.getByRole("button", { name })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "15 m" }));
    await waitFor(() => expect(posts.length).toBe(2));
    expect(posts[1].body.since).toBe(NOW_S - 900);
  });

  it("charts a row missing a key as null, not 0", async () => {
    const missing = { t: NOW_S - 10, r: Object.fromEntries(HISTORY_KEYS.filter((k) => k !== "nvml-fan/ada_temp").map((k) => [k, 33])) };
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 20), missing] }];
    render(<History />);
    const [temps] = await screen.findAllByTestId("line");
    const ada = seriesOf(temps).find((s) => s.label === "Ada");
    expect(ada?.data).toEqual([12, null]);
    expect(JSON.parse(temps.getAttribute("data-x") ?? "[]")).toEqual([(NOW_S - 20) * 1000, (NOW_S - 10) * 1000]);
  });

  it("charts fan rpm with exact labels and data", async () => {
    const missing = { t: NOW_S - 10, r: Object.fromEntries(HISTORY_KEYS.filter((k) => k !== "nvml-fan/ada_fan").map((k) => [k, 33])) };
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 20), missing] }];
    render(<History />);
    const [, , rpm] = await screen.findAllByTestId("line");
    expect(seriesOf(rpm)).toEqual([
      { label: "CPU Fan", data: [20, 33] },
      { label: "SYS Fan 1", data: [21, 33] },
      { label: "SYS Fan 2", data: [22, 33] },
      { label: "B70", data: [23, 33] },
      { label: "Blackwell", data: [24, 33] },
      { label: "Ada", data: [25, 33] },
    ]);
    expect(screen.getByText("Fan speed rpm")).toBeTruthy();
  });

  it("charts fan duty for all seven fans, EC duties as percent, and no GPU-only title", async () => {
    reply = [200, { ok: true, rows: [{ t: NOW_S - 10, r: { "ec/pwm1": 91, "ec/pwm4": 255, "nvml-fan/ada_fan": 38 } }] }];
    render(<History />);
    const [, , , duty] = await screen.findAllByTestId("line");
    const data = (label: string) => seriesOf(duty).find((s) => s.label === label)?.data;
    expect(data("CPU Fan")).toEqual([36]);
    expect(data("PCIE")).toEqual([100]);
    expect(data("Ada")).toEqual([38]);
    expect(seriesOf(duty)).toHaveLength(7);
    expect(screen.getByText("Fan duty %")).toBeTruthy();
    expect(screen.queryByText("GPU fan duty %")).toBeNull();
  });

  it("charts the B70 draw as the last Power series, a missing key as null", async () => {
    const missing = { t: NOW_S - 10, r: Object.fromEntries(HISTORY_KEYS.filter((k) => k !== "xe-b70-power/power_draw_w").map((k) => [k, 33])) };
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 20), missing] }];
    render(<History />);
    const [, power] = await screen.findAllByTestId("line");
    expect(seriesOf(power).at(-1)).toEqual({ label: "B70", data: [19, null] });
  });

  it("all seven charts share one x array", async () => {
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 20), FULL_ROW(NOW_S - 10)] }];
    render(<History />);
    const lines = await screen.findAllByTestId("line");
    expect(lines).toHaveLength(7);
    expect(new Set(lines.map((l) => l.getAttribute("data-x"))).size).toBe(1);
  });

  it("the power chart marks the budget from the status, and the temperature chart its bands", async () => {
    statusBody = { budget_w: 400 };
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 10)] }];
    render(<History />);
    const labels = () => screen.getAllByTestId("refline").map((el) => el.getAttribute("data-label"));
    await waitFor(() => expect(labels()).toContain("budget 400 W"));
    expect(labels()).toContain("critical band 85 °C");
    expect(labels()).toContain("hot band 75 °C");
  });

  it("captions a fresh reply with its row count and newest time in EST, and an empty reply as no rows", async () => {
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 30), FULL_ROW(NOW_S - 20), FULL_ROW(NOW_S - 10)] }];
    const { unmount } = render(<History />);
    expect(await screen.findByText("3 rows · newest 09:59:50 EST")).toBeTruthy();
    expect(screen.queryByText("the history recorder may not be running")).toBeNull();
    unmount();

    reply = [200, { ok: true, rows: [] }];
    render(<History />);
    // The caption and each chart's own empty state carry the same text, so every match is checked.
    expect((await screen.findAllByText("no rows in this window")).length).toBeGreaterThan(0);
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

  it("shows a loading block for each chart before the first reply", () => {
    render(<History />);
    expect(screen.getAllByLabelText("loading")).toHaveLength(7);
  });

  it("draws each temperature series in its entity colour", async () => {
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 10)] }];
    render(<History />);
    const [temps] = await screen.findAllByTestId("line");
    expect(JSON.parse(temps.getAttribute("data-colors") ?? "[]")).toEqual([
      ENTITY.cpu, ENTITY.blackwell, ENTITY.ada, ENTITY.b70, ENTITY.nvme, ENTITY.board,
    ]);
  });

  it("pins every series colour of the seven charts against the spec table", async () => {
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 10)] }];
    render(<History />);
    const lines = await screen.findAllByTestId("line");
    expect(lines).toHaveLength(7);
    expect(lines.map((l) => JSON.parse(l.getAttribute("data-colors") ?? "[]"))).toEqual([
      [COLOR.cyan, COLOR.violet, COLOR.green, COLOR.amber, COLOR.blue, COLOR.pink],
      [COLOR.violet, COLOR.green, COLOR.cyan, COLOR.amber],
      [COLOR.cyan, COLOR.blue, COLOR.pink, COLOR.amber, COLOR.violet, COLOR.green],
      [COLOR.cyan, COLOR.blue, COLOR.pink, COLOR.slate, COLOR.amber, COLOR.violet, COLOR.green],
      [COLOR.violet, COLOR.green, COLOR.amber],
      [COLOR.cyan, COLOR.violet],
      [COLOR.green],
    ]);
  });

  it("sets the temperature axis to 20 to 100 and the power axis to the budget times 1.05", async () => {
    statusBody = { budget_w: 400 };
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 10)] }];
    render(<History />);
    await waitFor(() => expect(screen.getAllByTestId("line")[1].getAttribute("data-ymax")).toBe(String(400 * 1.05)));
    const [temps, power] = screen.getAllByTestId("line");
    expect(temps.getAttribute("data-ymin")).toBe("20");
    expect(temps.getAttribute("data-ymax")).toBe("100");
    expect(power.getAttribute("data-ymin")).toBe("0");
  });

  it("colours the critical and hot bands and the budget line", async () => {
    statusBody = { budget_w: 400 };
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 10)] }];
    render(<History />);
    const colourOf = (label: string) => screen.getAllByTestId("refline").find((r) => r.getAttribute("data-label") === label)?.getAttribute("data-color");
    await waitFor(() => expect(colourOf("budget 400 W")).toBe(COLOR.red));
    expect(colourOf("critical band 85 °C")).toBe(COLOR.red);
    expect(colourOf("hot band 75 °C")).toBe(COLOR.orange);
  });

  it("charts at most 720 points, averaging pairs of a 1000-row reply into 500", async () => {
    const many = Array.from({ length: 1000 }, (_, i) => FULL_ROW(NOW_S - 1000 + i));
    reply = [200, { ok: true, rows: many }];
    render(<History />);
    await waitFor(() => expect(JSON.parse(screen.getAllByTestId("line")[0].getAttribute("data-x") ?? "[]")).toHaveLength(500));
  });

  it("dims the charts and shows stale after a failed poll", async () => {
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 10)] }];
    render(<History />);
    const line = (await screen.findAllByTestId("line"))[0];
    reply = [502, { ok: false, error: "bridge unreachable" }];
    fireEvent.click(screen.getByRole("button", { name: "6 h" }));
    expect(await screen.findByText("history unavailable: bridge unreachable")).toBeTruthy();
    expect(screen.getByText("stale")).toBeTruthy();
    let dim: HTMLElement | null = line;
    while (dim !== null && getComputedStyle(dim).opacity !== "0.55") dim = dim.parentElement;
    expect(dim).not.toBeNull();
  });

  it("pins the shared start and end on every chart", async () => {
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 10)] }];
    render(<History />);
    const lines = await screen.findAllByTestId("line");
    expect(lines).toHaveLength(7);
    for (const l of lines) {
      expect(l.getAttribute("data-xmin")).toBe(String((NOW_S - 3600) * 1000));
      expect(l.getAttribute("data-xmax")).toBe(String(NOW_S * 1000));
    }
  });

  it("a hover on one chart sets the same highlight on all seven", async () => {
    reply = [200, { ok: true, rows: [FULL_ROW(NOW_S - 10)] }];
    render(<History />);
    await screen.findAllByTestId("line");
    fireEvent.click(screen.getAllByTestId("hover")[0]);
    await waitFor(() => {
      const lines = screen.getAllByTestId("line");
      expect(lines).toHaveLength(7);
      for (const l of lines) expect(l.getAttribute("data-highlight")).toBe('[{"axisId":"t","dataIndex":0}]');
    });
  });
});
