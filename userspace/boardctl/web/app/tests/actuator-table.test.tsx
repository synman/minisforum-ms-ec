// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { ActuatorTable } from "@/components/views/ActuatorTable";
import { DASH, type ActuatorRow } from "@/lib/board-model";

afterEach(() => {
  cleanup();
});

const row = (key: string): ActuatorRow => ({
  id: key, key, now: "120", target: "100", stock: "0", range: "0 to 255", source: DASH,
  min: 0, max: 255, floor: 0, unit: "pwm", value: 120,
});
const ROWS = [row("ec/pwm1"), row("ec/pwm2")];

describe("ActuatorTable Curve action", () => {
  it.each([true, false])("with onCurve (compact=%s), every row has Set, Clear, Curve in that order and Curve calls onCurve with the row", (compact) => {
    const onCurve = vi.fn();
    const { container } = render(<ActuatorTable rows={ROWS} onOpen={vi.fn()} onCurve={onCurve} curveLabel={(k) => (k === "ec/pwm1" ? "Edit curve" : "View curve")} compact={compact} />);
    const rows = compact
      ? Array.from(container.querySelectorAll("[data-actuator-row]")) as HTMLElement[]
      : screen.getAllByRole("row").slice(1);
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getAllByRole("button").map((b) => b.textContent)).toEqual(["Set", "Clear", "Edit curve"]);
    expect(within(rows[1]).getAllByRole("button").map((b) => b.textContent)).toEqual(["Set", "Clear", "View curve"]);
    fireEvent.click(within(rows[1]).getByRole("button", { name: "View curve" }));
    expect(onCurve).toHaveBeenCalledWith(ROWS[1]);
  });

  it.each([true, false])("without onCurve (compact=%s), no row has a Curve button", (compact) => {
    render(<ActuatorTable rows={ROWS} onOpen={vi.fn()} compact={compact} />);
    expect(screen.queryByRole("button", { name: /^(View|Edit) curve$/ })).toBeNull();
    expect(screen.getAllByRole("button", { name: "Clear" })).toHaveLength(2);
  });
});
