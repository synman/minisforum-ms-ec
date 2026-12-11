// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import Fans from "@/components/views/Fans";
import CurveEditor from "@/components/CurveEditor";
import { LIST, ROUTES, serve } from "./fixtures";
import { SNAP_LIST, SNAP_STATUS } from "../fixtures/snap";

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
    expect(within(screen.getByRole("group", { name: "Blackwell" })).getAllByText("30%").length).toBeGreaterThan(0);
    expect(screen.getByText("Ada")).toBeTruthy();
    expect(within(screen.getByRole("group", { name: "Ada" })).getAllByText("35%").length).toBeGreaterThan(0);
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

describe("P3 Fans page on the live snapshot", () => {
  const snapRoutes = {
    "/api/board/status": SNAP_STATUS,
    "/api/board/list": SNAP_LIST,
    "/api/board/config": { doc: { clients: SNAP_STATUS.clients }, expect: "e" },
  };

  it("shows seven tiles with their speeds, in FAN_ROWS order, and no transient or none text", async () => {
    serve(snapRoutes, []);
    render(<Fans />);
    await waitFor(() =>
      expect(screen.getAllByTestId("fan-speed").map((n) => n.textContent)).toEqual([
        "2,433 rpm", "8,837 rpm", "1,816 rpm", "100%", "1,035 rpm", "30%", "38%",
      ]),
    );
    expect(screen.queryByText("transient")).toBeNull();
    expect(screen.queryByText("none")).toBeNull();
  });

  it("shows the driver chips in FAN_ROWS order", async () => {
    serve(snapRoutes, []);
    render(<Fans />);
    await waitFor(() =>
      expect(screen.getAllByText(/^(policy: .* curve|BIOS|unclaimed|outside boardctl: .*)$/).map((n) => n.textContent)).toEqual([
        "policy: CPU curve", "BIOS", "policy: Ada curve", "BIOS", "unclaimed",
        "outside boardctl: rtx-fan-curve.service", "outside boardctl: ada-fan-curve.service",
      ]),
    );
  });

  it.each([
    ["ec/pwm1", "operating point 49 °C, 91"],
    ["ec/pwm3", "operating point 44 °C, 79"],
    ["xe-b70-power/gt_min_mhz", "operating point 0, 400"],
  ])("the %s curve card draws its operating point", async (_key, label) => {
    serve(snapRoutes, []);
    render(<Fans />);
    expect(await screen.findByRole("img", { name: label })).toBeTruthy();
  });

  it("the CPU curve card shows its input, target, actual and floor chips", async () => {
    serve(snapRoutes, []);
    render(<Fans />);
    const card = (await screen.findByText(/CPU Fan curve/)).closest(".MuiCard-root") as HTMLElement;
    const chips = Array.from(card.querySelectorAll(".MuiChip-label")).map((n) => n.textContent);
    expect(chips).toEqual(["input 49 °C", "target 91", "now 91 (36%)", "floor 77"]);
  });

  it("the page header shows the profile, period and dwell", async () => {
    serve(snapRoutes, []);
    render(<Fans />);
    await screen.findByText(/CPU Fan curve/);
    const chips = Array.from(document.querySelectorAll(".MuiChip-label")).map((n) => n.textContent);
    expect(chips).toEqual(expect.arrayContaining(["profile balanced", "period 2 s", "dwell 10 s"]));
  });

  it("the B70 busy curve marker reads now 0 with no °C", async () => {
    serve(snapRoutes, []);
    render(<Fans />);
    const card = within(await screen.findByRole("group", { name: "xe-b70-power/gt_min_mhz points" }));
    expect(card.getByText("now 0")).toBeTruthy();
    expect(card.queryByText(/°C/)).toBeNull();
  });
});

describe("P3 CurveEditor", () => {
  it("a non-temperature input has no °C", () => {
    render(<CurveEditor label="b" points={[[0, 400], [1, 2800]]} bounds={{ min: 400, max: 2800 }} onChange={() => {}} now={0} unit="" />);
    expect(screen.getByText("now 0")).toBeTruthy();
    expect(screen.queryByText(/°C/)).toBeNull();
  });

  it("draws the floor as a labelled line", () => {
    render(<CurveEditor label="f" points={[[30, 40], [90, 200]]} bounds={{ min: 20, max: 255 }} onChange={() => {}} floor={77} />);
    expect(screen.getByText("floor 77")).toBeTruthy();
  });

  it("marks the actual value on the y axis and draws the curve in the accent colour", () => {
    const { container } = render(
      <CurveEditor label="a" points={[[30, 40], [90, 200]]} bounds={{ min: 0, max: 255 }} onChange={() => {}} actual={120} accent="#FFB454" />,
    );
    expect(screen.getByText("now 120")).toBeTruthy();
    expect(container.querySelector("polyline")?.getAttribute("stroke")).toBe("#FFB454");
  });

  it("draws four horizontal grid lines across the plot", () => {
    const { container } = render(<CurveEditor label="g" points={[[30, 40], [90, 200]]} bounds={{ min: 0, max: 255 }} onChange={() => {}} />);
    expect(container.querySelectorAll('line[stroke-dasharray="3 5"]').length).toBe(4);
    expect(container.querySelectorAll("polygon").length).toBe(1);
  });

  it("omits a floor or actual value outside the y range", () => {
    render(<CurveEditor label="o" points={[[30, 40], [90, 200]]} bounds={{ min: 0, max: 255 }} onChange={() => {}} floor={300} actual={300} />);
    expect(screen.queryByText("floor 300")).toBeNull();
    expect(screen.queryByText("now 300")).toBeNull();
  });

  it("omits the actual tick when it sits on the operating point, and keeps it when apart", () => {
    const pts: [number, number][] = [[30, 40], [90, 200]];
    const { unmount } = render(<CurveEditor label="a1" points={pts} bounds={{ min: 0, max: 255 }} onChange={() => {}} now={60} actual={120} />);
    expect(screen.queryByText("now 120")).toBeNull();
    unmount();
    render(<CurveEditor label="a2" points={pts} bounds={{ min: 0, max: 255 }} onChange={() => {}} now={60} actual={200} />);
    expect(screen.getByText("now 200")).toBeTruthy();
  });

  it("styles the point focus ring through a focus-visible rule", () => {
    const { container } = render(<CurveEditor label="r" points={[[30, 40], [90, 200]]} bounds={{ min: 0, max: 255 }} onChange={() => {}} />);
    expect(container.querySelector("style")?.textContent).toContain(":focus-visible");
  });
});
