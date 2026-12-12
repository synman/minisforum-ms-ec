// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import PageCurves from "@/components/PageCurves";
import type { PageCurve } from "@/lib/pages-model";

afterEach(() => {
  cleanup();
});

const row = (over: Partial<PageCurve>): PageCurve => ({
  profile: "quiet", active: true, key: "ec/pwm1", input: "ec/temp_cpu", points: [[30, 40], [90, 200]],
  kind: "none", notDriven: null, ...over,
});

describe("PageCurves: the curves a page owns", () => {
  it("shows the active chip on the active profile, Edit only on its row, and calls onEdit with the key", () => {
    const onEdit = vi.fn();
    render(
      <PageCurves
        title="All fan curves"
        rows={[row({}), row({ profile: "alpha", active: false, key: "ec/pwm2" })]}
        onEdit={onEdit}
      />,
    );
    expect(screen.getByText("All fan curves")).toBeTruthy();
    expect(screen.getAllByText("active")).toHaveLength(1);
    const edits = screen.getAllByRole("button", { name: "Edit" });
    expect(edits).toHaveLength(1);
    fireEvent.click(edits[0]);
    expect(onEdit).toHaveBeenCalledWith("ec/pwm1");
  });

  it("writes the points as x → y pairs and shows hysteresis or hold_s when present", () => {
    render(<PageCurves rows={[row({ hysteresis: 3 }), row({ key: "ec/pwm2", hold_s: 5, points: [[0, 0]] })]} onEdit={vi.fn()} />);
    expect(screen.getByText("Points 30 → 40, 90 → 200")).toBeTruthy();
    expect(screen.getByText("hysteresis 3")).toBeTruthy();
    expect(screen.getByText("hold_s 5")).toBeTruthy();
  });

  it("shows the not-driven chip with its tooltip for a key held by a target request", async () => {
    render(<PageCurves rows={[row({ kind: "target", notDriven: "not driven: target" })]} onEdit={vi.fn()} />);
    expect(screen.getByText("not driven: target")).toBeTruthy();
    fireEvent.mouseOver(screen.getByText("not driven: target"));
    expect(await screen.findByText("A curve drives a key only while it is managed and its request is none, transient or hold.")).toBeTruthy();
  });

  it("shows the not-managed chip for a key with no request", () => {
    render(<PageCurves rows={[row({ kind: null, notDriven: "not driven: not managed" })]} onEdit={vi.fn()} />);
    expect(screen.getByText("not driven: not managed")).toBeTruthy();
  });

  it("shows no not-driven chip for a driven curve", () => {
    render(<PageCurves rows={[row({ kind: "hold" })]} onEdit={vi.fn()} />);
    expect(screen.queryByText(/not driven/)).toBeNull();
  });

  it("shows the empty line with no rows", () => {
    render(<PageCurves title="GPU curves" rows={[]} onEdit={vi.fn()} />);
    expect(screen.getByText("No curves for this page.")).toBeTruthy();
  });
});
