// @vitest-environment jsdom
// Pins each rule of the set dialog reducer, the stock shown in the dialog and the actuator table (W4), the 401
// sign-out of a polled page, and the health route's reply, one test per rule so a mutant of any one goes red.
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import SetDialog from "@/components/SetDialog";
import { ActuatorTable } from "@/components/views/ActuatorTable";
import { usePoll } from "@/components/usePoll";
import { GET as health } from "@/app/api/health/route";
import { CLOSED_DIALOG, previewText, reduce, REASON_MAX, type DialogInfo, type DialogState } from "@/lib/set-dialog";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const INFO: DialogInfo = { now: "40", stock: "77", range: "0–255 pwm", min: 0, max: 255 };
const open = (mode: "set" | "clear" = "set"): DialogState =>
  reduce(CLOSED_DIALOG, { type: "open", mode, key: "ec/pwm2", info: INFO }).state;

describe("set dialog reducer rules", () => {
  it("closes on Confirm, so a second Confirm sends nothing", () => {
    const typed = reduce(open(), { type: "type", value: "120" }).state;
    const first = reduce(typed, { type: "confirm" });
    expect(first.effect).toBeDefined();
    expect(first.state.open).toBe(false);
    expect(reduce(first.state, { type: "confirm" }).effect).toBeUndefined();
  });

  it("accepts only whole numbers, since the daemon's set takes ints", () => {
    for (const v of ["3.5", "1e3", "0x10", " 7", ""]) {
      expect(previewText(reduce(open(), { type: "type", value: v }).state)).toBeNull();
    }
    expect(previewText(reduce(open(), { type: "type", value: "-5" }).state)).toBe(
      '{"key":"ec/pwm2","op":"set","persist":true,"value":-5}',
    );
  });

  it("caps the reason at REASON_MAX characters", () => {
    const s = reduce(open(), { type: "reason", text: "x".repeat(REASON_MAX + 50) }).state;
    expect(s.reason).toHaveLength(REASON_MAX);
  });

  it("closes on Cancel and sends nothing", () => {
    const typed = reduce(open(), { type: "type", value: "120" }).state;
    const r = reduce(typed, { type: "cancel" });
    expect(r.state.open).toBe(false);
    expect(r.effect).toBeUndefined();
  });

  it("toggles persist, and the preview follows it", () => {
    const typed = reduce(open(), { type: "type", value: "120" }).state;
    const off = reduce(typed, { type: "toggle" }).state;
    expect(off.persist).toBe(false);
    expect(previewText(off)).toContain('"persist":false');
  });
});

describe("stock value shown (W4)", () => {
  it("the dialog shows the stock value, not the current one", () => {
    render(<SetDialog state={open()} onEvent={() => {}} />);
    expect(screen.getByText("Now 40 · stock 77 · range 0 to 255")).toBeTruthy();
  });

  it("the actuator table shows each row's stock in the Stock column", () => {
    const row = { id: "ec/pwm2", key: "ec/pwm2", now: "40", target: "—", stock: "77", range: "0–255", source: "—",
                  min: 0, max: 255, floor: 77, unit: "pwm", value: 40 };
    render(<ActuatorTable rows={[row]} onOpen={() => {}} />);
    const cells = within(screen.getAllByRole("row")[1]).getAllByRole("cell").map((c) => c.textContent);
    const header = within(screen.getAllByRole("row")[0]).getAllByRole("columnheader").map((c) => c.textContent);
    expect(cells[header.indexOf("Stock")]).toBe("77");
  });
});

describe("polled pages and health", () => {
  it("a 401 from a polled route sends the browser to /signin", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ ok: false }), { status: 401 })));
    const assign = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign });
    function Probe() {
      usePoll("/api/board/status");
      return null;
    }
    render(<Probe />);
    await waitFor(() => expect(assign).toHaveBeenCalledWith("/signin"));
  });

  it("health answers exactly {ok: true} and nothing else", async () => {
    expect(await (await health()).json()).toEqual({ ok: true });
  });
});
