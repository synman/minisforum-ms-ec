// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import Fans from "@/components/views/Fans";
import CurveEditor from "@/components/CurveEditor";
import { LIST, ROUTES, serve } from "./fixtures";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("P1: a curve is never sent without Preview and Confirm", () => {
  it("disables Save until a preview exists, then sends one config_put per Confirm", async () => {
    const writes: string[] = [];
    serve(ROUTES, writes);
    render(<Fans />);
    await screen.findByText(/CPU Fan curve/);
    const save = screen.getByRole("button", { name: "Save curve" });
    expect((save as HTMLButtonElement).disabled).toBe(true);

    const point = screen.getByRole("slider", { name: "point 1" });
    fireEvent.keyDown(point, { key: "ArrowUp" });
    fireEvent.click(screen.getByRole("button", { name: "Preview changes" }));
    fireEvent.click(await screen.findByRole("button", { name: "Save curve" }));
    const confirm = await screen.findByRole("button", { name: "Confirm" });
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    await waitFor(() => expect(writes.length).toBe(1));

    // A confirmed save clears its preview, so Save stays disabled and a second Confirm has nothing to send.
    await waitFor(() => expect((screen.getByRole("button", { name: "Save curve" }) as HTMLButtonElement).disabled).toBe(true));
    const body = JSON.parse(writes[0]);
    expect(body.op).toBe("config_put");
    expect(body.expect).toBe("sig-1");
    expect(body.doc.clients.policy.profiles.quiet["ec/pwm1"].points[1]).toEqual([60, 121]);
  });

  it("drops a preview when its curve is edited, so Save never sends points that were not previewed", async () => {
    const writes: string[] = [];
    serve(ROUTES, writes);
    render(<Fans />);
    await screen.findByText(/CPU Fan curve/);
    const point = screen.getByRole("slider", { name: "point 1" });
    fireEvent.keyDown(point, { key: "ArrowUp" });
    fireEvent.click(screen.getByRole("button", { name: "Preview changes" }));
    await waitFor(() => expect((screen.getByRole("button", { name: "Save curve" }) as HTMLButtonElement).disabled).toBe(false));
    fireEvent.keyDown(point, { key: "ArrowUp" });
    await waitFor(() => expect((screen.getByRole("button", { name: "Save curve" }) as HTMLButtonElement).disabled).toBe(true));
    expect(writes.length).toBe(0);
  });
});

describe("P3: a curve outside the actuator's range never previews", () => {
  it("refuses Preview when a list refresh narrowed the range below a point", async () => {
    const writes: string[] = [];
    const narrowed = { ...LIST, actuators: { "ec/pwm1": { ...LIST.actuators["ec/pwm1"], max: 100 } } };
    serve({ ...ROUTES, "/api/board/list": narrowed }, writes);
    render(<Fans />);
    await screen.findByText(/CPU Fan curve/);
    fireEvent.click(screen.getByRole("button", { name: "Preview changes" }));
    await screen.findByText(/y is outside the actuator's range/);
    expect((screen.getByRole("button", { name: "Save curve" }) as HTMLButtonElement).disabled).toBe(true);
    expect(writes.length).toBe(0);
  });
});

describe("P4: a stale expect reloads and never resends", () => {
  it("shows the changed-config notice and sends nothing more", async () => {
    const writes: string[] = [];
    const fn = serve(ROUTES, writes, { ok: false, error: "the config entry changed since it was read; nothing was written, read it again" });
    render(<Fans />);
    await screen.findByText(/CPU Fan curve/);
    fireEvent.keyDown(screen.getByRole("slider", { name: "point 0" }), { key: "ArrowUp" });
    fireEvent.click(screen.getByRole("button", { name: "Preview changes" }));
    fireEvent.click(await screen.findByRole("button", { name: "Save curve" }));
    const reads = () => fn.mock.calls.filter((c) => String(c[0]) === "/api/board/config").length;
    const before = reads();
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    await screen.findByText(/The config changed since it was read/);
    expect(reads()).toBeGreaterThan(before);
    await new Promise((r) => setTimeout(r, 2300));
    expect(writes.length).toBe(1);
  });
});

describe("Fans page: GPU fan rows", () => {
  it("renders the Blackwell and Ada duty rows beside the board fans", async () => {
    const list = { ...LIST, readings: { ...LIST.readings, "nvml-fan/blackwell_fan": 30, "nvml-fan/ada_fan": 35 } };
    serve({ ...ROUTES, "/api/board/list": list }, []);
    render(<Fans />);
    expect(await screen.findByText("Blackwell")).toBeTruthy();
    expect(screen.getByText("30%")).toBeTruthy();
    expect(screen.getByText("Ada")).toBeTruthy();
    expect(screen.getByText("35%")).toBeTruthy();
  });
});

describe("page table: one test per row", () => {
  it("page 1 Fans: titles the CPU curve with its input and hysteresis, and shows the drag hint", async () => {
    serve(ROUTES, []);
    render(<Fans />);
    expect(await screen.findByText("CPU Fan curve · input ec/temp_cpu · hysteresis 3 °C")).toBeTruthy();
    expect(screen.getByText("Drag points to edit. Values snap to whole degrees and PWM steps.")).toBeTruthy();
  });

  it("page 2 CurveEditor: marks the input's current value and labels both ends of the x axis", () => {
    render(<CurveEditor label="cpu" points={[[30, 40], [60, 120], [90, 200]]} bounds={{ min: 0, max: 200 }} onChange={() => {}} now={61.4} />);
    expect(screen.getByText("now 61 °C")).toBeTruthy();
    expect(screen.getByText("25 °C")).toBeTruthy();
    expect(screen.getByText("95 °C")).toBeTruthy();
    cleanup();
    render(<CurveEditor label="cpu" points={[[30, 40], [90, 200]]} bounds={{ min: 0, max: 200 }} onChange={() => {}} />);
    expect(screen.queryByText(/^now /)).toBeNull();
  });
});
