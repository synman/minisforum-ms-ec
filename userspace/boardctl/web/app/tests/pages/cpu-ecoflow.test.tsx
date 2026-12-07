// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import Cpu from "@/components/views/Cpu";
import Ecoflow from "@/components/views/Ecoflow";
import { ROUTES, serve } from "./fixtures";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("page table: one test per row", () => {
  it("page 10 CPU: package temperature and power in whole units, trip at —, and no ec/temp_cpu caption", async () => {
    serve({ ...ROUTES, "/api/board/list": { actuators: {}, readings: { "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4": 61.6, "cpu/rapl.package-0.power_w": 38.4 } } }, []);
    render(<Cpu />);
    expect(await screen.findByText("62 °C")).toBeTruthy();
    expect(screen.getByText("trip at —")).toBeTruthy();
    expect(screen.getByText("38 W")).toBeTruthy();
    expect(screen.queryByText("ec/temp_cpu")).toBeNull();
  });

  it("page 11 EcoFlow: input and battery as whole numbers, — when missing", async () => {
    serve({ ...ROUTES, "/api/board/list": { actuators: {}, readings: { "ecoflow/input_watts": 123.6, "ecoflow/soc_percent": 55.2 } } }, []);
    render(<Ecoflow />);
    expect(await screen.findByText("input 124 W")).toBeTruthy();
    expect(screen.getByText("battery 55%")).toBeTruthy();
    cleanup();
    serve({ ...ROUTES, "/api/board/list": { actuators: {}, readings: {} } }, []);
    render(<Ecoflow />);
    expect(await screen.findByText("input —")).toBeTruthy();
    expect(screen.getByText("battery —")).toBeTruthy();
  });
});
