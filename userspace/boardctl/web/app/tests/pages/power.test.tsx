// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import Power from "@/components/views/Power";
import { BUDGET_GROUP, GPU_CARDS } from "@/lib/pages-model";
import { LIST, ROUTES, STATUS, serve, serveDaemon } from "./fixtures";
import { SNAP_LIST, SNAP_STATUS } from "../fixtures/snap";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const CONFIG400 = { doc: { budget_w: 400 }, expect: "e" };

describe("page 9 Power: each split bar is draw over limit, and the sum and budget_w lines", () => {
  it("draws one meter per split row at draw over limit", async () => {
    serve(
      {
        ...ROUTES,
        "/api/board/status": {
          ...STATUS,
          budget: { state: "ok", reason: "within budget", split: { "nvml-gpu/blackwell_power_limit_w": 200, "nvml-gpu/ada_power_limit_w": 0, "cpu-power/pl2_w": 170 } },
        },
        "/api/board/list": { readings: { "nvml-gpu/blackwell_power_draw_w": 50, "nvml-gpu/ada_power_draw_w": 10, "cpu/rapl.package-0.power_w": 0 }, actuators: {} },
      },
      [],
    );
    render(<Power />);
    const bar = await screen.findByRole("progressbar", { name: "Blackwell" });
    expect(bar.getAttribute("aria-valuenow")).toBe("25");
    expect(await screen.findByText("Sum 60 W of 370 W")).toBeTruthy();
    expect(await screen.findByText("budget_w 400 W")).toBeTruthy();
    expect(await screen.findByText("25% of limit")).toBeTruthy();
  });

  it("page 9 Power: a split with no cpu-power/pl2_w renders the limit sum as — W, and a missing GPU draw renders the draw as —", async () => {
    const partialStatus = {
      ...STATUS,
      budget: { state: "ok", reason: "within budget", split: { "nvml-gpu/blackwell_power_limit_w": 200, "nvml-gpu/ada_power_limit_w": 0 } },
    };
    serve({ ...ROUTES, "/api/board/status": partialStatus, "/api/board/list": { readings: { "nvml-gpu/blackwell_power_draw_w": 50, "nvml-gpu/ada_power_draw_w": 10, "cpu/rapl.package-0.power_w": 0 }, actuators: {} } }, []);
    render(<Power />);
    expect(await screen.findByText("Sum 60 W of — W")).toBeTruthy();
    expect(screen.getByText("a budget limit is missing")).toBeTruthy();
    cleanup();
    serve({ ...ROUTES, "/api/board/status": partialStatus, "/api/board/list": { readings: { "nvml-gpu/blackwell_power_draw_w": 50, "cpu/rapl.package-0.power_w": 0 }, actuators: {} } }, []);
    render(<Power />);
    expect(await screen.findByText("Sum — W of — W")).toBeTruthy();
  });

  it("page 9 Power: with Blackwell and Ada draws but no CPU package reading, the draw renders — and the limit sum still shows", async () => {
    serve(
      {
        ...ROUTES,
        "/api/board/status": {
          ...STATUS,
          budget: { state: "ok", reason: "within budget", split: { "nvml-gpu/blackwell_power_limit_w": 200, "nvml-gpu/ada_power_limit_w": 0, "cpu-power/pl2_w": 170 } },
        },
        "/api/board/list": { readings: { "nvml-gpu/blackwell_power_draw_w": 50, "nvml-gpu/ada_power_draw_w": 10 }, actuators: {} },
      },
      [],
    );
    render(<Power />);
    expect(await screen.findByText("Sum — W of 370 W")).toBeTruthy();
  });

  it("page 9 Power: budget_w 399.6 renders as whole watts, budget_w 400 W", async () => {
    serve({ ...ROUTES, "/api/board/config": { doc: { budget_w: 399.6 }, expect: "sig" }, "/api/board/list": { readings: {}, actuators: {} } }, []);
    render(<Power />);
    expect(await screen.findByText("budget_w 400 W")).toBeTruthy();
  });

  it("page 9 Power: the Power page renders one bar probe and one line probe", async () => {
    serve(
      {
        ...ROUTES, "/api/board/status": SNAP_STATUS, "/api/board/list": SNAP_LIST, "/api/board/config": CONFIG400,
        "/api/history": { ok: true, rows: [{ t: Math.floor(Date.now() / 1000) - 60, r: { "nvml-gpu/blackwell_power_draw_w": 50 } }] },
      },
      [],
    );
    render(<Power />);
    expect(await screen.findByTestId("bar")).toBeTruthy();
    expect(screen.getByTestId("line")).toBeTruthy();
  });
});

describe("Power page header and stale body", () => {
  const dimmedAncestor = (el: HTMLElement | null): HTMLElement | null => {
    for (let cur = el; cur; cur = cur.parentElement) if (getComputedStyle(cur).opacity === "0.55") return cur;
    return null;
  };

  it("the header names the page and a failed status poll shows stale and dims the body", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string) =>
      url === "/api/board/status"
        ? new Response(JSON.stringify({ ok: false, error: "bridge down" }), { status: 502 })
        : new Response(JSON.stringify(ROUTES[url] ?? {}), { status: 200 }),
    ));
    render(<Power />);
    expect(screen.getByRole("heading", { name: "Power budget", level: 2 })).toBeTruthy();
    expect(await screen.findByText("stale")).toBeTruthy();
    expect(dimmedAncestor(screen.getByRole("heading", { name: "Board draw", level: 3 }))).not.toBeNull();
  });

  it("a live page is not dimmed", async () => {
    serve({ ...ROUTES, "/api/board/status": STATUS, "/api/board/list": LIST }, []);
    render(<Power />);
    await screen.findByRole("heading", { name: "Board draw", level: 3 });
    expect(screen.queryByText("stale")).toBeNull();
    expect(dimmedAncestor(screen.getByRole("heading", { name: "Board draw", level: 3 }))).toBeNull();
  });
});

describe("B70 power draw: the Power page block outside the budget", () => {
  const B70 = GPU_CARDS.find((c) => c.name === "B70")!;

  it("the B70 block reads B70 · not in budget with its cap and draw, — when the draw is missing", async () => {
    expect(B70.name).toBe("B70");
    serve({ ...ROUTES, "/api/board/list": { readings: { "xe-b70-power/power_cap_w": 275, "xe-b70-power/power_draw_w": 140 }, actuators: {} } }, []);
    render(<Power />);
    const block = await screen.findByRole("group", { name: "B70 · not in budget" });
    expect(within(block).getByText("140 W of 275 W")).toBeTruthy();
    cleanup();
    serve({ ...ROUTES, "/api/board/list": { readings: { "xe-b70-power/power_cap_w": 275 }, actuators: {} } }, []);
    render(<Power />);
    const bare = await screen.findByRole("group", { name: "B70 · not in budget" });
    expect(within(bare).getByText("— of 275 W")).toBeTruthy();
  });
});

describe("Power charts on the live snapshot", () => {
  it("allocation chart stacks the three budget limits and marks the budget", async () => {
    serve({ ...ROUTES, "/api/board/status": SNAP_STATUS, "/api/board/list": SNAP_LIST, "/api/board/config": CONFIG400 }, []);
    render(<Power />);
    const bar = await screen.findByTestId("bar");
    expect(bar.getAttribute("data-series")).toBe('[{"label":"Blackwell","data":[110]},{"label":"Ada","data":[80]},{"label":"CPU PL2","data":[170]}]');
    const ref = within(bar).getByTestId("refline");
    expect(ref.getAttribute("data-axis")).toBe("x");
    expect(ref.getAttribute("data-value")).toBe("400");
    expect(ref.getAttribute("data-label")).toBe("budget 400 W");
  });

  it("the last-hour chart marks the budget and the limit sum", async () => {
    const now = Math.floor(Date.now() / 1000);
    serve(
      {
        ...ROUTES, "/api/board/status": SNAP_STATUS, "/api/board/list": SNAP_LIST, "/api/board/config": CONFIG400,
        "/api/history": { ok: true, rows: [{ t: now - 60, r: { "nvml-gpu/blackwell_power_draw_w": 50 } }] },
      },
      [],
    );
    render(<Power />);
    const line = await screen.findByTestId("line");
    const refs = within(line).getAllByTestId("refline");
    expect(refs.map((r) => r.getAttribute("data-label"))).toEqual(["budget 400 W", "limits 360 W"]);
  });
});

describe("Budget controls: Set, Clear and Curve on each of the five budget rows", () => {
  const BUDGET_KEYS = [
    "nvml-gpu/blackwell_power_limit_w",
    "nvml-gpu/ada_power_limit_w",
    "cpu-power/pl1_w",
    "cpu-power/pl2_w",
    "xe-b70-power/power_cap_w",
  ];

  it("each budget row offers Set, Clear and Curve, and the Power curves list is shown", async () => {
    serve(
      {
        ...ROUTES,
        "/api/board/status": SNAP_STATUS,
        "/api/board/list": SNAP_LIST,
        "/api/board/config": { doc: { budget_w: 400, clients: SNAP_STATUS.clients }, expect: "e" },
      },
      [],
    );
    render(<Power />);
    expect(await screen.findByText("Budget controls")).toBeTruthy();
    expect(screen.getByText("Power curves")).toBeTruthy();
    for (const key of BUDGET_KEYS) {
      const row = await waitFor(() => {
        const found = screen.getAllByRole("row").find((r) => within(r).queryAllByRole("button").length > 0 && r.textContent?.includes(key));
        if (!found) throw new Error(`no budget row for ${key} yet`);
        return found;
      });
      expect(within(row).getAllByRole("button").map((b) => b.textContent)).toEqual(["Set", "Clear", expect.stringMatching(/^(View|Edit) curve$/)]);
    }
  });

  it("a refused Set on Power shows its error in the page notice", async () => {
    const writes: string[] = [];
    serve(
      {
        ...ROUTES,
        "/api/board/status": SNAP_STATUS,
        "/api/board/list": SNAP_LIST,
        "/api/board/config": { doc: { budget_w: 400, manage: [...BUDGET_GROUP, "xe-b70-power/power_cap_w"], clients: SNAP_STATUS.clients }, expect: "e" },
      },
      writes,
      { ok: false, error: "boom" },
    );
    render(<Power />);
    const row = await waitFor(() => {
      const found = screen.getAllByRole("row").find((r) => within(r).queryAllByRole("button").length > 0 && r.textContent?.includes("xe-b70-power/power_cap_w"));
      if (!found) throw new Error("no power_cap_w row yet");
      return found;
    });
    fireEvent.click(within(row).getByRole("button", { name: "Set" }));
    fireEvent.change(await screen.findByRole("textbox", { name: "Value" }), { target: { value: "300" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("Not sent: boom")).toBeTruthy();
    expect(writes.length).toBe(1);
  });
});

describe("Budget controls: a Set that takes control, then a curve save", () => {
  it("reloads the page's config after the take-control, so the curve save carries the new signature", async () => {
    const writes: string[] = [];
    const doc = { budget_w: 400, clients: { policy: { profile: "quiet", profiles: { quiet: {} } } } };
    const fn = serveDaemon(
      { ...ROUTES, "/api/board/status": SNAP_STATUS, "/api/board/list": SNAP_LIST, "/api/board/config": { doc, expect: "sig-1" } },
      writes,
    );
    render(<Power />);
    const rowOf = () => screen.getAllByRole("row").find((r) => within(r).queryAllByRole("button").length > 0 && r.textContent?.includes("xe-b70-power/power_cap_w"));
    const row = await waitFor(() => {
      const found = rowOf();
      if (!found) throw new Error("no power_cap_w row yet");
      return found;
    });
    const reads = () => fn.mock.calls.filter((c) => String(c[0]) === "/api/board/config").length;
    fireEvent.click(within(row).getByRole("button", { name: "Set" }));
    fireEvent.change(await screen.findByRole("textbox", { name: "Value" }), { target: { value: "300" } });
    const before = reads();
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("Sent.")).toBeTruthy();
    // The take-control claims the key, then the hook's read and the page's read both run again.
    expect(JSON.parse(writes[0]).doc.manage).toEqual(["xe-b70-power/power_cap_w"]);
    await waitFor(() => expect(reads()).toBeGreaterThanOrEqual(before + 2));
    const again = await waitFor(() => rowOf() as HTMLElement);
    fireEvent.click(within(again).getByRole("button", { name: "View curve" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Add" }));
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Input" }), { target: { value: "xe-b70-power/busy" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Preview" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("xe-b70-power/power_cap_w: curve saved.")).toBeTruthy();
    expect(JSON.parse(writes[writes.length - 1]).expect).toBe("sig-2");
  });
});
