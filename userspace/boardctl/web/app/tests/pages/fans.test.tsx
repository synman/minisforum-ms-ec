// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import Fans from "@/components/views/Fans";
import CurveEditor from "@/components/CurveEditor";
import { LIST, ROUTES, serve, serveDaemon } from "./fixtures";
import { SNAP_LIST, SNAP_STATUS } from "../fixtures/snap";
import { pageCurves } from "@/lib/pages-model";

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
    // Both reads reload: the page's and the Set dialog's, so neither keeps the stale signature.
    await waitFor(() => expect(reads()).toBeGreaterThanOrEqual(before + 2));
    await new Promise((r) => setTimeout(r, 2300));
    expect(writes.length).toBe(1);
  });

  it("Reload config reloads the page's read and the Set dialog's read", async () => {
    const fn = serve(ROUTES, []);
    render(<Fans />);
    await screen.findByText(/CPU Fan curve/);
    const reads = () => fn.mock.calls.filter((c) => String(c[0]) === "/api/board/config").length;
    await waitFor(() => expect(reads()).toBe(2));
    fireEvent.click(screen.getByRole("button", { name: "Reload config" }));
    await waitFor(() => expect(reads()).toBe(4));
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
    // The seven tiles come first; the Fan controls table below repeats each row's driver, so only the tiles are compared.
    await waitFor(() =>
      expect(screen.getAllByText(/^(policy: .* curve|BIOS|unclaimed|outside boardctl: .*)$/).slice(0, 7).map((n) => n.textContent)).toEqual([
        "policy: CPU curve", "BIOS", "policy: Ada curve", "BIOS", "unclaimed",
        "outside boardctl: rtx-fan-curve.service", "outside boardctl: ada-fan-curve.service",
      ]),
    );
  });

  it.each([
    ["ec/pwm1", "operating point 49 °C, 91"],
    ["ec/pwm3", "operating point 44 °C, 79"],
  ])("the %s curve card draws its operating point", async (_key, label) => {
    serve(snapRoutes, []);
    render(<Fans />);
    expect(await screen.findByRole("img", { name: label })).toBeTruthy();
  });

  it("shows no non-fan curve: the B70 power curve moved to the GPUs page", async () => {
    serve(snapRoutes, []);
    render(<Fans />);
    await screen.findByText(/CPU Fan curve/);
    // The fixture does hold the B70 curve, so its absence below comes from the page's owner filter.
    expect(pageCurves({ clients: SNAP_STATUS.clients }, SNAP_STATUS, () => true).map((r) => r.key)).toContain("xe-b70-power/gt_min_mhz");
    expect(screen.queryByText("xe-b70-power/gt_min_mhz")).toBeNull();
    expect(screen.queryByRole("img", { name: "operating point 0, 400" })).toBeNull();
    expect(screen.queryByRole("group", { name: "xe-b70-power/gt_min_mhz points" })).toBeNull();
    expect(screen.queryByText("Other policy curves")).toBeNull();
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

describe("Fan controls: Set, Clear and Curve on each visible fan duty row", () => {
  const rowOf = (key: string) =>
    screen.getAllByRole("row").find((r) => within(r).queryAllByRole("button").length > 0 && r.textContent?.includes(key));
  const fanRoutes = (status: unknown) => ({
    "/api/board/status": status,
    "/api/board/list": SNAP_LIST,
    "/api/board/config": { doc: { clients: SNAP_STATUS.clients }, expect: "e" },
  });

  it("every visible duty row has Set, Clear and Curve", async () => {
    serve(fanRoutes(SNAP_STATUS), []);
    render(<Fans />);
    await waitFor(() => expect(rowOf("ec/pwm1")).toBeTruthy());
    for (const key of ["ec/pwm1", "ec/pwm2", "ec/pwm3", "ec/pwm4", "xe-b70/fan", "nvml-fan/blackwell_fan", "nvml-fan/ada_fan"]) {
      expect(within(rowOf(key) as HTMLElement).getAllByRole("button").map((b) => b.textContent)).toEqual(["Set", "Clear", expect.stringMatching(/^(View|Edit) curve$/)]);
    }
  });

  it("a fan the UI setting hides gets no row, so no Set, Clear or Curve", async () => {
    serve(fanRoutes({ ...SNAP_STATUS, clients: { ...SNAP_STATUS.clients, ui: { hide_fans: ["ec/pwm4"] } } }), []);
    render(<Fans />);
    await waitFor(() => expect(rowOf("ec/pwm1")).toBeTruthy());
    expect(rowOf("ec/pwm4")).toBeUndefined();
  });

  it("Curve opens the curve dialog for that key", async () => {
    serve(fanRoutes(SNAP_STATUS), []);
    render(<Fans />);
    await waitFor(() => expect(rowOf("ec/pwm1")).toBeTruthy());
    fireEvent.click(within(rowOf("ec/pwm1") as HTMLElement).getByRole("button", { name: /^(View|Edit) curve$/ }));
    expect(await screen.findByText("Curve: ec/pwm1")).toBeTruthy();
  });

  it("a curve saved from the Curve dialog reloads both the page's config and the hook's", async () => {
    const writes: string[] = [];
    const fn = serve(ROUTES, writes);
    render(<Fans />);
    await waitFor(() => expect(rowOf("ec/pwm1")).toBeTruthy());
    const reads = () => fn.mock.calls.filter((c) => String(c[0]) === "/api/board/config").length;
    fireEvent.click(within(rowOf("ec/pwm1") as HTMLElement).getByRole("button", { name: /^(View|Edit) curve$/ }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Edit" }));
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Input" }), { target: { value: "ec/fan_cpu" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Preview" }));
    const before = reads();
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("ec/pwm1: curve saved.")).toBeTruthy();
    await waitFor(() => expect(reads()).toBeGreaterThanOrEqual(before + 2));
  });

  it("a Set that takes control reloads the page's config too, so the next curve save is not stale", async () => {
    const writes: string[] = [];
    const fn = serveDaemon(ROUTES, writes);
    render(<Fans />);
    await waitFor(() => expect(rowOf("ec/pwm1")).toBeTruthy());
    const reads = () => fn.mock.calls.filter((c) => String(c[0]) === "/api/board/config").length;
    fireEvent.click(within(rowOf("ec/pwm1") as HTMLElement).getByRole("button", { name: "Set" }));
    fireEvent.change(await screen.findByRole("textbox", { name: "Value" }), { target: { value: "100" } });
    const before = reads();
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("Sent.")).toBeTruthy();
    expect(JSON.parse(writes[0]).op).toBe("config_put");
    // The hook's read and the page's read both run again after the take-control.
    await waitFor(() => expect(reads()).toBeGreaterThanOrEqual(before + 2));
    // The Set dialog closes with a transition; the rows are reachable again once it has gone.
    const row = await waitFor(() => rowOf("ec/pwm1") as HTMLElement);
    fireEvent.click(within(row).getByRole("button", { name: "Edit curve" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Edit" }));
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Input" }), { target: { value: "ec/fan_cpu" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Preview" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("ec/pwm1: curve saved.")).toBeTruthy();
    expect(JSON.parse(writes[writes.length - 1]).expect).toBe("sig-2");
  });

  it("an inline curve save reloads the Set dialog's config too, so the next take-control is not stale", async () => {
    const writes: string[] = [];
    serveDaemon(ROUTES, writes);
    render(<Fans />);
    await screen.findByText(/CPU Fan curve/);
    fireEvent.keyDown(screen.getByRole("slider", { name: "point 1" }), { key: "ArrowUp" });
    fireEvent.click(screen.getByRole("button", { name: "Preview changes" }));
    fireEvent.click(await screen.findByRole("button", { name: "Save curve" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("ec/pwm1: saved.")).toBeTruthy();
    expect(JSON.parse(writes[0]).expect).toBe("sig-1");
    // The hook's config must read sig-2 before the Set, or its take-control would carry sig-1 and be refused.
    const row = await waitFor(() => rowOf("ec/pwm1") as HTMLElement);
    await waitFor(() => expect(within(row).getByRole("button", { name: "Edit curve" })).toBeTruthy());
    await new Promise((r) => setTimeout(r, 50));
    fireEvent.click(within(rowOf("ec/pwm1") as HTMLElement).getByRole("button", { name: "Set" }));
    fireEvent.change(await screen.findByRole("textbox", { name: "Value" }), { target: { value: "100" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("Sent.")).toBeTruthy();
    expect(JSON.parse(writes[1]).expect).toBe("sig-2");
  });

  it("the Curve button reads Edit curve for a key with an active curve and View curve for one without", async () => {
    const list = { ...LIST, actuators: { ...LIST.actuators, "ec/pwm2": { ...LIST.actuators["ec/pwm1"] } } };
    serve({ ...ROUTES, "/api/board/list": list }, []);
    render(<Fans />);
    await waitFor(() => expect(rowOf("ec/pwm2")).toBeTruthy());
    await waitFor(() => expect(within(rowOf("ec/pwm1") as HTMLElement).getByRole("button", { name: "Edit curve" })).toBeTruthy());
    expect(within(rowOf("ec/pwm2") as HTMLElement).getByRole("button", { name: "View curve" })).toBeTruthy();
  });

  it("All fan curves lists the inactive profiles too, with Edit only on the active one", async () => {
    const doc = {
      clients: {
        policy: {
          profile: "quiet",
          profiles: {
            quiet: { "ec/pwm1": { input: "ec/temp_cpu", points: [[30, 40], [90, 200]] } },
            alpha: { "ec/pwm1": { input: "ec/temp_cpu", points: [[30, 10], [90, 20]] } },
          },
        },
      },
    };
    serve({ ...ROUTES, "/api/board/config": { doc, expect: "sig-1" } }, []);
    render(<Fans />);
    await screen.findByText("All fan curves");
    await waitFor(() => expect(screen.getByText("alpha")).toBeTruthy());
    expect(screen.getAllByRole("button", { name: "Edit" })).toHaveLength(1);
  });
});
