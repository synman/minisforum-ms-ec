// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import Power from "@/components/views/Power";
import { GPU_CARDS } from "@/lib/pages-model";
import { ROUTES, STATUS, serve } from "./fixtures";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("page 9 Power: each split bar is draw over limit, and the sum and budget_w lines", () => {
  it("names each split part, draws one bar at 25% for 50 W of 200 W, and reads the board sum against budget_w", async () => {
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
    expect(await screen.findByText("Blackwell")).toBeTruthy();
    expect(await screen.findByText("Sum 60 W of 370 W")).toBeTruthy();
    expect(await screen.findByText("budget_w 400 W")).toBeTruthy();
    const bars = await screen.findAllByRole("progressbar");
    expect(bars).toHaveLength(2);
    expect(bars[0].getAttribute("aria-valuenow")).toBe("25");
  });

  it("page 9 Power: a split with no cpu-power/pl2_w renders the limit sum as — W, and a missing GPU draw renders the draw as —", async () => {
    const partialStatus = {
      ...STATUS,
      budget: { state: "ok", reason: "within budget", split: { "nvml-gpu/blackwell_power_limit_w": 200, "nvml-gpu/ada_power_limit_w": 0 } },
    };
    serve({ ...ROUTES, "/api/board/status": partialStatus, "/api/board/list": { readings: { "nvml-gpu/blackwell_power_draw_w": 50, "nvml-gpu/ada_power_draw_w": 10, "cpu/rapl.package-0.power_w": 0 }, actuators: {} } }, []);
    render(<Power />);
    expect(await screen.findByText("Sum 60 W of — W")).toBeTruthy();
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
});

describe("B70 power draw: GPU card and the Power page row outside the budget", () => {
  const B70 = GPU_CARDS.find((c) => c.name === "B70")!;

  it("page 9 Power: the B70 row reads B70 · not in budget with its cap and draw, — when the draw is missing", async () => {
    serve({ ...ROUTES, "/api/board/list": { readings: { "xe-b70-power/power_cap_w": 275, "xe-b70-power/power_draw_w": 140 }, actuators: {} } }, []);
    render(<Power />);
    const row = (await screen.findByText("B70 · not in budget")).closest("tr");
    expect(row?.textContent).toBe("B70 · not in budget275 W140 W");
    cleanup();
    serve({ ...ROUTES, "/api/board/list": { readings: { "xe-b70-power/power_cap_w": 275 }, actuators: {} } }, []);
    render(<Power />);
    const bare = (await screen.findByText("B70 · not in budget")).closest("tr");
    expect(bare?.textContent).toBe("B70 · not in budget275 W—");
  });
});
