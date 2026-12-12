// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import CurveDialog from "@/components/CurveDialog";
import { sendBoardWrite } from "@/components/useBoardWrite";
import { activeCurve, curveButtonLabel, curveProblem, curveWriteBody, newCurve } from "@/lib/curve-config";

vi.mock("@/components/useBoardWrite", () => ({ sendBoardWrite: vi.fn() }));

const STALE = "The config changed since it was read. It was reloaded and nothing was written.";

const DOC = {
  clients: {
    policy: {
      profile: "quiet",
      profiles: {
        quiet: { "ec/pwm1": { input: "ec/temp_board2", points: [[30, 0], [60, 121]], hold_s: 5 } },
      },
    },
  },
};
const LIST = {
  actuators: {
    "ec/pwm1": { value: 120, min: 0, max: 255, unit: "pwm", floor: 0 },
    "ec/pwm2": { value: 90, min: 0, max: 255, unit: "pwm", floor: 0 },
  },
  readings: { "ec/temp_board2": 44 },
};

function setup(over: Partial<Parameters<typeof CurveDialog>[0]> = {}) {
  const props = {
    actuatorKey: "ec/pwm1" as string | null,
    doc: DOC as unknown,
    expect: "sig-1",
    list: LIST as unknown,
    status: { requests: { "ec/pwm1": { kind: "none" }, "ec/pwm2": { kind: "transient" } } } as unknown,
    onClose: vi.fn(),
    onResult: vi.fn(),
    reloadConfig: vi.fn(),
    ...over,
  };
  render(<CurveDialog {...props} />);
  return props;
}

const input = () => screen.getByRole("textbox", { name: "Input" }) as HTMLInputElement;
const setInput = (v: string) => fireEvent.change(input(), { target: { value: v } });
const press = (name: string) => fireEvent.click(screen.getByRole("button", { name }));

beforeEach(() => {
  vi.mocked(sendBoardWrite).mockReset();
});

afterEach(() => {
  cleanup();
});

describe("CurveDialog state table", () => {
  it("row 1: closed, actuatorKey set, shows the active curve read-only with Edit, or the no-curve line with Add", () => {
    setup();
    expect(screen.getByText("Profile quiet · input ec/temp_board2")).toBeTruthy();
    expect(screen.getByText("Points 30 → 0, 60 → 121")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Edit" })).toBeTruthy();
    cleanup();
    setup({ actuatorKey: "ec/pwm2" });
    expect(screen.getByText("No curve for ec/pwm2 in profile quiet.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Add" })).toBeTruthy();
  });

  it("row 2: viewing, Edit opens the editor with the curve's input, hysteresis and points", () => {
    setup({ doc: { clients: { policy: { profile: "quiet", profiles: { quiet: { "ec/pwm1": { input: "ec/temp_board2", points: [[30, 0], [60, 121]], hysteresis: 3 } } } } } } });
    press("Edit");
    expect(input().value).toBe("ec/temp_board2");
    expect((screen.getByRole("textbox", { name: "Hysteresis" }) as HTMLInputElement).value).toBe("3");
    expect(screen.getByRole("slider", { name: "point 0" })).toBeTruthy();
    expect(screen.getByRole("slider", { name: "point 1" })).toBeTruthy();
  });

  it("row 3: viewing, Add opens the editor with newCurve(bounds)", () => {
    setup({ actuatorKey: "ec/pwm2" });
    press("Add");
    expect(input().value).toBe("");
    setInput("ec/temp_board2");
    press("Preview");
    expect(screen.getByText(curveWriteBody(DOC, "sig-1", "ec/pwm2", { ...newCurve({ min: 0, max: 255 }), input: "ec/temp_board2" })!)).toBeTruthy();
  });

  it("row 4: editing, a field change while previewed drops the preview", async () => {
    setup();
    press("Edit");
    press("Preview");
    expect(screen.getByRole("button", { name: "Confirm" })).toBeTruthy();
    // The preview dialog is modal, so the field is read by its aria-label directly, not by role.
    // A different value: React fires no change for an unchanged one.
    fireEvent.change(document.querySelector('input[aria-label="Input"]')!, { target: { value: "ec/fan_cpu" } });
    await waitFor(() => expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull());
    expect(sendBoardWrite).not.toHaveBeenCalled();
  });

  it("row 5: editing, Preview with a curveProblem shows it and previews nothing", () => {
    setup();
    press("Edit");
    setInput("nosep");
    press("Preview");
    expect(screen.getByText("input must be a key containing '/'")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
    expect(sendBoardWrite).not.toHaveBeenCalled();
  });

  it("row 6: editing, Preview with a valid curve opens PreviewConfirm with exactly curveWriteBody", () => {
    setup();
    press("Edit");
    setInput("ec/fan_cpu");
    press("Preview");
    const expected = curveWriteBody(DOC, "sig-1", "ec/pwm1", { input: "ec/fan_cpu", points: [[30, 0], [60, 121]], hold_s: 5 })!;
    expect(screen.getByText("Confirm curve for ec/pwm1")).toBeTruthy();
    expect(screen.getByText(expected)).toBeTruthy();
  });

  it("row 7: previewed, Cancel returns to editing with the edits kept", async () => {
    setup();
    press("Edit");
    setInput("ec/fan_cpu");
    press("Preview");
    press("Cancel");
    await waitFor(() => expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull());
    expect(input().value).toBe("ec/fan_cpu");
  });

  it("row 8: previewed, Confirm sends exactly one write with the previewed body, and a second Confirm sends nothing", async () => {
    // The send stays in flight across the second click; it resolves only after the second click.
    let finish: (r: { ok: boolean; status: number; error: string | null }) => void = () => {};
    vi.mocked(sendBoardWrite).mockReturnValue(new Promise((resolve) => { finish = resolve; }));
    const p = setup();
    press("Edit");
    setInput("ec/fan_cpu");
    press("Preview");
    const confirm = screen.getByRole("button", { name: "Confirm" });
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    await waitFor(() => expect(sendBoardWrite).toHaveBeenCalledTimes(1));
    finish({ ok: true, status: 200, error: null });
    await waitFor(() => expect(p.onClose).toHaveBeenCalledTimes(1));
    expect(sendBoardWrite).toHaveBeenCalledTimes(1);
    expect(vi.mocked(sendBoardWrite).mock.calls[0][0]).toBe(curveWriteBody(DOC, "sig-1", "ec/pwm1", { input: "ec/fan_cpu", points: [[30, 0], [60, 121]], hold_s: 5 }));
  });

  it("row 9: sending, ok closes, reports the save and reloads the config once", async () => {
    vi.mocked(sendBoardWrite).mockResolvedValue({ ok: true, status: 200, error: null });
    const p = setup();
    press("Edit");
    setInput("ec/fan_cpu");
    press("Preview");
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(p.onClose).toHaveBeenCalledTimes(1));
    expect(p.onResult).toHaveBeenCalledWith("ec/pwm1: curve saved.", true);
    expect(p.reloadConfig).toHaveBeenCalledTimes(1);
  });

  it("row 10: sending, a stale refusal closes, reports it and reloads the config once", async () => {
    vi.mocked(sendBoardWrite).mockResolvedValue({ ok: false, status: 409, error: "config changed since it was read" });
    const p = setup();
    press("Edit");
    setInput("ec/fan_cpu");
    press("Preview");
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(p.onClose).toHaveBeenCalledTimes(1));
    expect(p.onResult).toHaveBeenCalledWith(STALE, false);
    expect(p.reloadConfig).toHaveBeenCalledTimes(1);
  });

  it("row 11: sending, another error stays in editing with the edits kept", async () => {
    vi.mocked(sendBoardWrite).mockResolvedValue({ ok: false, status: 500, error: "boom" });
    const p = setup();
    press("Edit");
    setInput("ec/fan_cpu");
    press("Preview");
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(p.onResult).toHaveBeenCalledWith("ec/pwm1: curve not saved, boom", false));
    expect(p.onClose).not.toHaveBeenCalled();
    await waitFor(() => expect(input().value).toBe("ec/fan_cpu"));
  });

  it("row 12: any state, Close or Escape closes and sends nothing", async () => {
    const p = setup();
    press("Edit");
    setInput("ec/fan_cpu");
    press("Preview");
    press("Cancel");
    await waitFor(() => expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull());
    press("Close");
    expect(p.onClose).toHaveBeenCalledTimes(1);
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(p.onClose).toHaveBeenCalledTimes(2);
    expect(sendBoardWrite).not.toHaveBeenCalled();
  });

  it("row 13: no range in the list, or no active profile, shows the matching message with no Edit or Add", () => {
    setup({ list: { actuators: {}, readings: {} } });
    expect(screen.getByText("ec/pwm1 has no range in the list, so a curve cannot be checked.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
    cleanup();
    // A key with no curve and no range: the no-curve line shows, but Add must not.
    setup({ actuatorKey: "ec/pwm2", list: { actuators: {}, readings: {} } });
    expect(screen.getByText("ec/pwm2 has no range in the list, so a curve cannot be checked.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Add" })).toBeNull();
    cleanup();
    setup({ doc: { clients: { policy: {} } } });
    expect(screen.getByText("The config has no active policy profile.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add" })).toBeNull();
  });
});

describe("lib/curve-config", () => {
  it("activeCurve: returns the active profile's entry, and null profile or curve when any link is missing", () => {
    expect(activeCurve(DOC, "ec/pwm1").curve?.points).toEqual([[30, 0], [60, 121]]);
    expect(activeCurve(DOC, "ec/pwm1").curve?.hold_s).toBe(5);
    expect(activeCurve(DOC, "ec/pwm2")).toEqual({ profile: "quiet", curve: null });
    expect(activeCurve({}, "ec/pwm1")).toEqual({ profile: null, curve: null });
    expect(activeCurve({ clients: { policy: { profile: "gone", profiles: {} } } }, "ec/pwm1")).toEqual({ profile: null, curve: null });
    expect(activeCurve({ clients: { policy: { profile: "q", profiles: { q: { "ec/pwm1": { points: [] } } } } } }, "ec/pwm1").curve).toBeNull();
  });

  it("curveWriteBody replaces an existing entry with the edited fields, adds a missing one, and never mutates the doc", () => {
    const before = JSON.stringify(DOC);
    const replaced = JSON.parse(curveWriteBody(DOC, "sig-1", "ec/pwm1", { input: "ec/fan_cpu", points: [[10, 1], [20, 2]] })!);
    expect(replaced.op).toBe("config_put");
    expect(replaced.expect).toBe("sig-1");
    // hold_s is an edited field now: a curve without it removes it (the dialog prefills it, so blank means none).
    expect(replaced.doc.clients.policy.profiles.quiet["ec/pwm1"]).toEqual({ input: "ec/fan_cpu", points: [[10, 1], [20, 2]] });
    const held = JSON.parse(curveWriteBody(DOC, "sig-1", "ec/pwm1", { input: "ec/fan_cpu", points: [[10, 1], [20, 2]], hold_s: 30 })!);
    expect(held.doc.clients.policy.profiles.quiet["ec/pwm1"]).toEqual({ input: "ec/fan_cpu", points: [[10, 1], [20, 2]], hold_s: 30 });
    const kept = JSON.parse(curveWriteBody({ clients: { policy: { profile: "q", profiles: { q: { "a/b": { input: "c/d", points: [], extra: 1 } } } } } }, "s", "a/b", { input: "c/d", points: [[0, 0], [1, 1]] })!);
    expect(kept.doc.clients.policy.profiles.q["a/b"]).toEqual({ input: "c/d", points: [[0, 0], [1, 1]], extra: 1 });
    const added = JSON.parse(curveWriteBody(DOC, "sig-1", "ec/pwm2", { input: "ec/fan_cpu", points: [[10, 1], [20, 2]] })!);
    expect(added.doc.clients.policy.profiles.quiet["ec/pwm2"]).toEqual({ input: "ec/fan_cpu", points: [[10, 1], [20, 2]] });
    expect(JSON.stringify(DOC)).toBe(before);
  });

  it("curveWriteBody writes an edited hysteresis into the entry", () => {
    const body = JSON.parse(curveWriteBody(DOC, "sig-1", "ec/pwm1", { input: "ec/fan_cpu", points: [[10, 1], [20, 2]], hysteresis: 3 })!);
    expect(body.doc.clients.policy.profiles.quiet["ec/pwm1"]).toEqual({ input: "ec/fan_cpu", points: [[10, 1], [20, 2]], hysteresis: 3 });
  });

  it("curveButtonLabel: Edit curve when the active profile has the key's curve, View curve otherwise", () => {
    expect(curveButtonLabel(DOC, "ec/pwm1")).toBe("Edit curve");
    expect(curveButtonLabel(DOC, "ec/pwm2")).toBe("View curve");
    expect(curveButtonLabel({}, "ec/pwm1")).toBe("View curve");
  });

  it("newCurve starts at the bounds: points run from the range minimum to the range maximum", () => {
    expect(newCurve({ min: 0, max: 255 })).toEqual({ input: "", points: [[40, 0], [80, 255]] });
  });

  it("curveWriteBody returns null without an active profile or a non-object doc", () => {
    expect(curveWriteBody({}, "s", "ec/pwm1", { input: "a/b", points: [[0, 0], [1, 1]] })).toBeNull();
    expect(curveWriteBody(null, "s", "ec/pwm1", { input: "a/b", points: [[0, 0], [1, 1]] })).toBeNull();
  });

  it("curveProblem: a missing '/' and a curveFault both report a message; a good curve reports none", () => {
    const bounds = { min: 0, max: 255 };
    expect(curveProblem({ input: "nosep", points: [[0, 0], [1, 1]] }, bounds)).toBe("input must be a key containing '/'");
    // The input check comes first: a bad input with an out-of-range y reports the input, not the y.
    expect(curveProblem({ input: "nosep", points: [[0, 0], [1, 300]] }, bounds)).toBe("input must be a key containing '/'");
    expect(curveProblem({ input: "nosep", points: [[0, 0], [1, 300]] }, bounds)).not.toBe("y is outside the actuator's range");
    expect(curveProblem({ input: "a/b", points: [[0, 0], [1, 300]] }, bounds)).toBe("y is outside the actuator's range");
    expect(curveProblem({ input: "a/b", points: [[0, 0], [1, 1]] }, bounds)).toBeNull();
    expect(curveProblem({ input: "a/b", points: [[0, 0], [1, 1]], hold_s: 3600 }, bounds)).toBeNull();
    expect(curveProblem({ input: "a/b", points: [[0, 0], [1, 1]], hold_s: 3601 }, bounds)).toBe("hold_s must be a number from 0 to 3600");
    expect(curveProblem({ input: "a/b", points: [[0, 0], [1, 1]], hold_s: -1 }, bounds)).toBe("hold_s must be a number from 0 to 3600");
  });

  it("hold_s: Edit prefills it, a changed value is written, blank removes it, and an out-of-range value is refused", async () => {
    setup();
    press("Edit");
    // Read by aria-label: the preview dialog is modal and closes with a transition after Cancel.
    const hold = () => document.querySelector('input[aria-label="hold_s"]') as HTMLInputElement;
    expect(hold().value).toBe("5");
    fireEvent.change(hold(), { target: { value: "30" } });
    press("Preview");
    expect(screen.getByText(curveWriteBody(DOC, "sig-1", "ec/pwm1", { input: "ec/temp_board2", points: [[30, 0], [60, 121]], hold_s: 30 })!)).toBeTruthy();
    press("Cancel");
    await waitFor(() => expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull());
    fireEvent.change(hold(), { target: { value: "" } });
    press("Preview");
    expect(screen.getByText(curveWriteBody(DOC, "sig-1", "ec/pwm1", { input: "ec/temp_board2", points: [[30, 0], [60, 121]] })!)).toBeTruthy();
    press("Cancel");
    await waitFor(() => expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull());
    fireEvent.change(hold(), { target: { value: "4000" } });
    press("Preview");
    expect(screen.getByText("hold_s must be a number from 0 to 3600")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
  });

  it("not driven: an unmanaged or held key shows why a saved curve does nothing; a driven key shows nothing", () => {
    setup({ status: { requests: { "ec/pwm1": { kind: "target" } } } });
    expect(screen.getByText("not driven: target")).toBeTruthy();
    expect(screen.getByText(/A saved curve does nothing on ec\/pwm1/)).toBeTruthy();
    cleanup();
    setup({ status: { requests: {} } });
    expect(screen.getByText("not driven: not managed")).toBeTruthy();
    cleanup();
    setup();
    expect(screen.queryByText(/not driven/)).toBeNull();
  });
});
