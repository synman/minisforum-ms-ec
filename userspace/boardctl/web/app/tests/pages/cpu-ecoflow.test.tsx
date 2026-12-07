// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import Cpu from "@/components/views/Cpu";
import Ecoflow from "@/components/views/Ecoflow";
import { SNAP_LIST, SNAP_STATUS } from "../fixtures/snap";
import { tempBand, tint } from "@/lib/tokens";
import { ROUTES, serve } from "./fixtures";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("page table: one test per row", () => {
  it("CPU on the live snapshot", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Cpu />);
    const temp = within(await screen.findByRole("group", { name: "Package temperature" }));
    expect(temp.getByTestId("stat-value").textContent).toBe("44 °C");
    expect(temp.getByTestId("stat-caption").textContent).toBe("hottest core 44 °C · no trip point published");
    const power = within(screen.getByRole("group", { name: "Package power" }));
    expect(power.getByTestId("stat-value").textContent).toBe("20 W");
    expect(power.getByTestId("stat-caption").textContent).toBe("PL1 100 W · PL2 170 W");
    expect(power.getByLabelText("Package power").getAttribute("data-value")).toBe("20");
    expect(power.getByLabelText("Package power").getAttribute("data-max")).toBe("170");
    const freq = within(screen.getByRole("group", { name: "Peak frequency" }));
    expect(freq.getByTestId("stat-value").textContent).toBe("4,843 MHz");
    expect(freq.getByTestId("stat-caption").textContent).toBe("11 of 24 cores above idle");
    const throttle = within(screen.getByRole("group", { name: "Throttle events" }));
    expect(throttle.getByTestId("stat-value").textContent).toBe("125");
    expect(throttle.getByTestId("stat-caption").textContent).toBe("package · 306 core");

    const bar = JSON.parse(screen.getByTestId("bar").getAttribute("data-x") ?? "[]") as string[];
    expect(bar).toEqual(Array.from({ length: 24 }, (_, i) => String(i)));
    const series = JSON.parse(screen.getByTestId("bar").getAttribute("data-series") ?? "[]") as { data: number[] }[];
    expect(series[0].data.slice(0, 4)).toEqual([3691, 4843, 3273, 4568]);
    expect(screen.getAllByRole("img", { name: /^core \d+ \d+ °C$/ })).toHaveLength(24);
    expect(screen.getByTestId("bar").getAttribute("data-ymax")).toBe("5500");
    expect(JSON.parse(screen.getByTestId("bar").getAttribute("data-colormap") ?? "null")).toEqual({
      type: "piecewise", thresholds: [1000, 3000, 4500], colors: ["#1E2A3D", "#5AA9FF", "#4CC9F0", "#9B8CFF"],
    });
    for (const band of ["< 45", "45–59", "60–74", "75–84", "≥ 85"]) expect(screen.getByText(band)).toBeTruthy();
    const cell = screen.getAllByRole("img", { name: /^core \d+ \d+ °C$/ })[0];
    const value = Number(/(\d+) °C$/.exec(cell.getAttribute("aria-label") ?? "")?.[1]);
    expect(getComputedStyle(cell).backgroundColor.replace(/\s/g, "")).toBe(tint(tempBand(value).color, 0.22));
    expect(screen.queryByText(/trip at/)).toBeNull();
    expect(screen.getByText("EC CPU 49 °C")).toBeTruthy();
    expect(screen.getByText("NVMe0 30 °C")).toBeTruthy();
    expect(screen.getByText("DIMM 1 36 °C")).toBeTruthy();
    expect(screen.getByText("NIC 55 °C")).toBeTruthy();
  });

  it("CPU: whole units and no ec/temp_cpu caption", async () => {
    serve({ ...ROUTES, "/api/board/list": { actuators: {}, readings: { "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4": 61.6, "cpu/rapl.package-0.power_w": 38.4 } } }, []);
    render(<Cpu />);
    expect(await screen.findByText("62 °C")).toBeTruthy();
    expect(screen.getByText("38 W")).toBeTruthy();
    expect(screen.queryByText("ec/temp_cpu")).toBeNull();
  });

  it("EcoFlow on the live snapshot", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Ecoflow />);
    const battery = within(await screen.findByRole("group", { name: "Battery" }));
    expect(battery.getByTestId("stat-value").textContent).toBe("98%");
    expect(battery.getByTestId("stat-caption").textContent).toBe("reserve 60% · min 15%");
    expect(battery.getByLabelText("Battery").getAttribute("data-value")).toBe("98");
    const input = within(screen.getByRole("group", { name: "Input" }));
    expect(input.getByTestId("stat-value").textContent).toBe("59 W");
    expect(input.getByTestId("stat-caption").textContent).toBe("AC 67 W · solar 0 W");
    expect(within(screen.getByRole("group", { name: "Output" })).getByTestId("stat-value").textContent).toBe("59 W");
    expect(within(screen.getByRole("group", { name: "Runtime" })).getByTestId("stat-value").textContent).toBe("98 h 59 min");
    expect(screen.getByTestId("pie").getAttribute("data-series")).toBe(
      JSON.stringify([{ label: "AC", value: 67 }, { label: "Solar", value: 0 }]),
    );
    expect(screen.getByRole("img", { name: "min discharge 15%" })).toBeTruthy();
    expect(screen.getByRole("img", { name: "backup reserve 60%" })).toBeTruthy();
    expect(screen.getByRole("img", { name: "max charge 100%" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Charge limits" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Timeouts" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Switches" })).toBeTruthy();
    expect(screen.getByText("X-Boost")).toBeTruthy();
    expect(screen.getByText("DC output off")).toBeTruthy();
    const xboost = screen.getByText((_, el) => el?.tagName === "TD" && el.textContent === "ecoflow/xboost").closest("tr");
    expect(within(xboost as HTMLElement).getByText("on")).toBeTruthy();
  });

  it("EcoFlow: whole numbers, — when missing", async () => {
    serve({ ...ROUTES, "/api/board/list": { actuators: {}, readings: { "ecoflow/input_watts": 123.6, "ecoflow/soc_percent": 55.2 } } }, []);
    render(<Ecoflow />);
    expect(within(await screen.findByRole("group", { name: "Input" })).getByTestId("stat-value").textContent).toBe("124 W");
    expect(within(screen.getByRole("group", { name: "Battery" })).getByTestId("stat-value").textContent).toBe("55%");
    cleanup();
    serve({ ...ROUTES, "/api/board/list": { actuators: {}, readings: {} } }, []);
    render(<Ecoflow />);
    await screen.findByText("no input power");
    const values = screen.getAllByTestId("stat-value");
    expect(values).toHaveLength(4);
    for (const v of values) expect(v.textContent).toBe("—");
    expect(screen.queryByTestId("gauge")).toBeNull();
    expect(screen.queryByTestId("pie")).toBeNull();
  });
});

describe("CPU and EcoFlow loading and stale states", () => {
  it("CPU: shows a loading block until the first list reply", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<Cpu />);
    expect(screen.getAllByLabelText("loading")).toHaveLength(8);
  });

  it("CPU: a failed status poll marks the page stale and dims the cards", async () => {
    stubStatusDown();
    render(<Cpu />);
    expect(await screen.findByText("stale")).toBeTruthy();
    const dim = screen.getByRole("group", { name: "Package temperature" }).closest(".MuiGrid-container")?.parentElement;
    expect(getComputedStyle(dim as HTMLElement).opacity).toBe("0.55");
  });

  it("EcoFlow: shows a loading block until the first list reply", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<Ecoflow />);
    expect(screen.getAllByLabelText("loading")).toHaveLength(7);
  });

  it("EcoFlow: a failed status poll marks the page stale and dims the cards", async () => {
    stubStatusDown();
    render(<Ecoflow />);
    expect(await screen.findByText("stale")).toBeTruthy();
    const dim = screen.getByRole("group", { name: "Battery" }).closest(".MuiGrid-container")?.parentElement;
    expect(getComputedStyle(dim as HTMLElement).opacity).toBe("0.55");
  });
});

/** The status route fails; the list route answers with the live snapshot. */
function stubStatusDown() {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/api/board/status") throw new Error("down");
    return new Response(JSON.stringify(url === "/api/board/list" ? SNAP_LIST : {}), { status: 200 });
  }));
}
