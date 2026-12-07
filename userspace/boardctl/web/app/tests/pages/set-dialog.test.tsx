// @vitest-environment jsdom
import type { ReactElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import Cpu from "@/components/views/Cpu";
import Ecoflow from "@/components/views/Ecoflow";
import Gpus from "@/components/views/Gpus";
import SetDialog from "@/components/SetDialog";
import { CLOSED_DIALOG, reduce } from "@/lib/set-dialog";
import { ROUTES, serve } from "./fixtures";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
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

describe("page table: one test per row", () => {
  it("page 3 SetDialog: shows the now, stock and range line, the labelled fields and the exact JSON", () => {
    const opened = reduce(CLOSED_DIALOG, {
      type: "open",
      mode: "set",
      key: "nvml-gpu/blackwell_gfx_offset_mhz",
      info: { now: "+180", stock: "0", range: "-300 to +200", min: -300, max: 200 },
    }).state;
    const typed = reduce(opened, { type: "type", value: "150" }).state;
    const withReason = reduce(typed, { type: "reason", text: "quieter gaming profile" }).state;
    render(<SetDialog state={withReason} onEvent={() => {}} />);
    expect(screen.getByText("Now +180 · stock 0 · range -300 to 200")).toBeTruthy();
    expect(screen.getAllByText("New value")).toHaveLength(2);
    expect(screen.getAllByText("Reason, optional")).toHaveLength(2);
    expect(screen.getByRole("textbox", { name: "Value" })).toBeTruthy();
    expect(screen.getByRole("textbox", { name: "Reason" })).toBeTruthy();
    expect(screen.getByRole("checkbox", { name: "Persist across restarts" })).toBeTruthy();
    expect(screen.getByLabelText("Will send").textContent).toBe(
      '{"key":"nvml-gpu/blackwell_gfx_offset_mhz","op":"set","persist":true,"reason":"quieter gaming profile","value":150}',
    );
    expect(screen.getByRole("button", { name: "Confirm" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeTruthy();
  });
});
