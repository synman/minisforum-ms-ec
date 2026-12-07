// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import Gpus from "@/components/views/Gpus";
import { GPU_CARDS, gpuCard } from "@/lib/pages-model";
import { ROUTES, serve } from "./fixtures";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("page table: one test per row", () => {
  it("page 4 GPUs: one card per GPU with whole-MHz clocks, the differ flag and VBIOS rows", async () => {
    serve(
      {
        ...ROUTES,
        "/api/board/list": {
          actuators: {},
          readings: {
            "nvml-gpu/blackwell_gfx_clock_mhz": 2100.4,
            "nvml-gpu/blackwell_mem_clock_mhz": 14001,
            "nvml-gpu/blackwell_offset_states_differ": 0,
            "nvml-gpu/blackwell_vbios_rev": 7,
            "nvml-gpu/ada_offset_states_differ": 3,
            "xe-b70-power/gt_act_mhz": 1800.6,
            "xe-b70-power/power_cap_w": 225,
          },
        },
      },
      [],
    );
    render(<Gpus />);
    expect(await screen.findByText(/gfx clock\s+2100 MHz/)).toBeTruthy();
    expect(screen.getByText(/mem clock\s+14001 MHz/)).toBeTruthy();
    expect(screen.getByText(/mem clock\s+—/)).toBeTruthy();
    expect(screen.getByText(/gt clock\s+1801 MHz/)).toBeTruthy();
    expect(screen.getByText(/power cap\s+225 W/)).toBeTruthy();
    expect(screen.getByText(/differ\s+P0=P2/)).toBeTruthy();
    expect(screen.getByText(/differ\s+P0≠P2/)).toBeTruthy();
    expect(screen.getByText(/nvml-gpu\/blackwell_vbios_rev\s+7/)).toBeTruthy();
  });
});

describe("B70 power draw: GPU card and the Power page row outside the budget", () => {
  const B70 = GPU_CARDS.find((c) => c.name === "B70")!;

  it("gpuCard B70 shows the power draw in W, — when the key is missing", () => {
    const shown = gpuCard({ actuators: {}, readings: { "xe-b70-power/power_draw_w": 140 } }, {}, B70);
    expect(shown.clocks).toContainEqual({ label: "power draw", value: "140 W" });
    const missing = gpuCard({ actuators: {}, readings: {} }, {}, B70);
    expect(missing.clocks).toContainEqual({ label: "power draw", value: "—" });
  });
});
