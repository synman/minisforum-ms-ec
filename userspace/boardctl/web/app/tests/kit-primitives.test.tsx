// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { SectionHeader } from "@/components/kit/SectionHeader";
import { ArcGauge } from "@/components/kit/ArcGauge";
import { GradientMeter } from "@/components/kit/GradientMeter";
import { SparkCell } from "@/components/kit/SparkCell";
import { DriverChip, SignedChip, StatePill, TempChip } from "@/components/kit/chips";
import { EmptyState, StaleChip } from "@/components/kit/states";
import { Panel } from "@/components/views/Panel";
import { ActuatorTable } from "@/components/views/ActuatorTable";
import type { ActuatorRow } from "@/lib/board-model";

afterEach(cleanup);

const row = (over: Partial<ActuatorRow>): ActuatorRow => ({
  id: "ec/pwm1", key: "ec/pwm1", now: "91", target: "—", stock: "—", range: "0–255",
  source: "—", min: 0, max: 255, floor: null, unit: "", value: 91, ...over,
});

const chipOf = (text: string) => screen.getByText(text).closest(".MuiChip-root") as HTMLElement;

describe("SectionHeader", () => {
  it("renders the title as a level 3 heading, subtitle and action", () => {
    render(<SectionHeader title="Fans" subtitle="7 fans" action={<button>Reload</button>} />);
    expect(screen.getByRole("heading", { name: "Fans", level: 3 })).toBeTruthy();
    expect(screen.getByText("7 fans")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Reload" })).toBeTruthy();
  });
});

describe("ArcGauge", () => {
  it("passes value, max and text to the gauge", () => {
    render(<ArcGauge value={37} max={400} gradient="power" text="37 W" label="Board draw" />);
    const g = screen.getByTestId("gauge");
    expect(g.getAttribute("data-value")).toBe("37");
    expect(g.getAttribute("data-max")).toBe("400");
    expect(g.getAttribute("data-text")).toBe("37 W");
    expect(g.getAttribute("aria-label")).toBe("Board draw");
  });

  it("clamps value to max", () => {
    render(<ArcGauge value={450} max={400} gradient="power" text="" label="x" />);
    expect(screen.getByTestId("gauge").getAttribute("data-value")).toBe("400");
  });

  it("renders the empty state for null", () => {
    render(<ArcGauge value={null} max={400} gradient="power" text="" label="x" />);
    expect(screen.queryByTestId("gauge")).toBeNull();
    expect(screen.getByText("—")).toBeTruthy();
  });
});

describe("GradientMeter", () => {
  it("shows a progressbar with its percentage and the value text", () => {
    render(<GradientMeter label="Blackwell" value={50} max={200} valueText="50 W of 200 W" />);
    expect(screen.getByRole("progressbar", { name: "Blackwell" }).getAttribute("aria-valuenow")).toBe("25");
    expect(screen.getByText("50 W of 200 W")).toBeTruthy();
  });

  it("places a marker at its scaled position", () => {
    render(
      <GradientMeter label="Blackwell" value={50} max={255} valueText="x"
        markers={[{ at: 77, label: "floor 30%" }]} />,
    );
    // The spec's formula ((at - min) / (max - min)) * 100 yields 30.19607843137255; the spec's literal
    // "30.196078431372548" differs only in the last float digit, so the check is numeric.
    const left = (screen.getByRole("img", { name: "floor 30%" }) as HTMLElement).style.left;
    expect(parseFloat(left)).toBeCloseTo(30.196078431372548, 12);
    expect(left.endsWith("%")).toBe(true);
  });

  it("fills from the left with the gradient spanning the whole track", () => {
    const { container } = render(<GradientMeter label="Blackwell" value={50} max={200} valueText="x" />);
    const fill = container.querySelector("[data-meter-fill]") as HTMLElement;
    // 25 % filled; a 400 % background keeps the fill showing the gradient's first quarter (green), not its red end.
    expect(fill.style.width).toBe("25%");
    expect(fill.style.backgroundSize).toBe("400% 100%");
  });

  it("the fill keeps the track's rounded ends", () => {
    const { container } = render(<GradientMeter label="Blackwell" value={50} max={200} valueText="x" />);
    const fill = container.querySelector("[data-meter-fill]") as HTMLElement;
    expect(getComputedStyle(fill).borderRadius).toBe("999px");
  });

  it("an empty meter keeps a finite background size", () => {
    const { container } = render(<GradientMeter label="Idle" value={0} max={200} valueText="x" />);
    const fill = container.querySelector("[data-meter-fill]") as HTMLElement;
    expect(fill.style.width).toBe("0%");
    expect(fill.style.backgroundSize).toBe("100% 100%");
  });

  it("bar percentage honours a nonzero min", () => {
    render(<GradientMeter label="Load" value={1600} min={400} max={2800} valueText="x" />);
    // (1600 - 400) / (2800 - 400) = 50; a formula ignoring min would give 57.14.
    expect(screen.getByRole("progressbar", { name: "Load" }).getAttribute("aria-valuenow")).toBe("50");
  });

  it("marker position honours a nonzero min", () => {
    render(
      <GradientMeter label="Load" value={1600} min={400} max={2800} valueText="x"
        markers={[{ at: 1600, label: "half" }]} />,
    );
    // (1600 - 400) / (2800 - 400) * 100 = 50; a formula ignoring min would give 57.142857...
    expect((screen.getByRole("img", { name: "half" }) as HTMLElement).style.left).toBe("50%");
  });

  it("renders no bar when max is null", () => {
    render(<GradientMeter label="Blackwell" value={50} max={null} valueText="50 W" />);
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.getByText("50 W")).toBeTruthy();
  });
});

describe("SparkCell", () => {
  it("exposes the area and line selectors of MUI X 9", () => {
    render(<SparkCell data={[1, 2, 3]} color="#4CC9F0" />);
    const keys = JSON.parse(screen.getByTestId("spark").getAttribute("data-sx") ?? "[]") as string[];
    expect(keys).toContain("& .MuiLineChart-area");
    expect(keys).toContain("& .MuiLineChart-line");
    expect(keys).not.toContain("& .MuiAreaElement-root");
  });

  it("a flat series gets a y span of at least 10% of its magnitude, centred on the data", () => {
    render(<SparkCell data={[50, 50, 50]} color="#4CC9F0" />);
    const spark = screen.getByTestId("spark");
    const ymin = Number(spark.getAttribute("data-ymin"));
    const ymax = Number(spark.getAttribute("data-ymax"));
    expect(ymax - ymin).toBeGreaterThanOrEqual(5);
    expect((ymin + ymax) / 2).toBe(50);
  });

  it("an explicit min is kept as passed", () => {
    render(<SparkCell data={[50, 60, 70]} color="#4CC9F0" min={0} />);
    expect(screen.getByTestId("spark").getAttribute("data-ymin")).toBe("0");
  });
});

describe("chips", () => {
  it("TempChip bands", () => {
    const cases: [number, string][] = [[31, "cool"], [44, "cool"], [49, "normal"], [60, "warm"], [75, "hot"], [85, "critical"]];
    for (const [c, band] of cases) {
      const { unmount } = render(<TempChip c={c} />);
      expect(chipOf(`${c} °C`).getAttribute("data-band")).toBe(band);
      unmount();
    }
  });

  it("TempChip null shows the dash with no band", () => {
    render(<TempChip c={null} />);
    expect(chipOf("—").hasAttribute("data-band")).toBe(false);
  });

  it("SignedChip signs its value", () => {
    const { unmount } = render(<SignedChip label="gfx" value={180} unit=" MHz" />);
    expect(screen.getByText("gfx +180 MHz")).toBeTruthy();
    unmount();
    render(<SignedChip label="gfx" value={-200} unit=" MHz" />);
    expect(screen.getByText("gfx −200 MHz")).toBeTruthy();
  });

  it("StatePill colours by state", () => {
    const { unmount } = render(<StatePill state="running" />);
    expect(chipOf("running").className).toContain("MuiChip-colorSuccess");
    unmount();
    render(<StatePill state="faulted" />);
    expect(chipOf("faulted").className).toContain("MuiChip-colorError");
  });

  it("DriverChip renders its label", () => {
    render(<DriverChip driver={{ kind: "policy", label: "curve", input: "cpu" }} />);
    expect(screen.getByText("curve")).toBeTruthy();
  });
});

describe("states", () => {
  it("StaleChip shows or hides", () => {
    const { unmount } = render(<StaleChip show />);
    expect(screen.getByText("stale")).toBeTruthy();
    unmount();
    const { container } = render(<StaleChip show={false} />);
    expect(container.firstChild).toBeNull();
  });

  it("EmptyState renders its text", () => {
    render(<EmptyState text="Nothing here" />);
    expect(screen.getByText("Nothing here")).toBeTruthy();
  });
});

describe("Panel", () => {
  it("keeps its title and children and renders an action", () => {
    render(<Panel title="Split" action={<button>Go</button>}>body</Panel>);
    expect(screen.getByRole("heading", { name: "Split", level: 3 })).toBeTruthy();
    expect(screen.getByText("body")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Go" })).toBeTruthy();
  });
});

describe("ActuatorTable", () => {
  it("shows a StatePill for a source, — for none, and keeps Set and Clear", () => {
    const rows = [row({ source: "budget" }), row({ id: "ec/pwm2", key: "ec/pwm2", source: "—" })];
    const onOpen = vi.fn();
    render(<ActuatorTable rows={rows} onOpen={onOpen} />);
    expect(screen.getByText("budget").closest(".MuiChip-root")).not.toBeNull();
    expect(screen.getAllByRole("button", { name: "Set" })).toHaveLength(2);
    expect(screen.getAllByRole("button", { name: "Clear" })).toHaveLength(2);
    fireEvent.click(screen.getAllByRole("button", { name: "Set" })[0]);
    expect(onOpen).toHaveBeenCalledWith("set", rows[0]);
  });

  it("compact stacks one row per key with the full key as title, no table", () => {
    const rows = [row({ id: "xe-b70-power/gt_min_mhz", key: "xe-b70-power/gt_min_mhz", source: "budget", target: "400", stock: "400", range: "400–2800 MHz" })];
    const onOpen = vi.fn();
    const { container } = render(<ActuatorTable rows={rows} onOpen={onOpen} compact />);
    expect(container.querySelector("table")).toBeNull();
    expect(container.querySelectorAll("[data-actuator-row]")).toHaveLength(1);
    expect(screen.getByText("gt_min_mhz").getAttribute("title")).toBe("xe-b70-power/gt_min_mhz");
    expect(screen.getByText("target 400 · stock 400 · 400–2800 MHz")).toBeTruthy();
    expect(screen.getByText("budget").closest(".MuiChip-root")).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(onOpen).toHaveBeenCalledWith("clear", rows[0]);
  });

  it("the range bar grows from the left in both layouts", () => {
    const r = row({ value: 400, min: 400, max: 2800 });
    for (const compact of [false, true]) {
      const { container, unmount } = render(<ActuatorTable rows={[r, row({ id: "x/y", key: "x/y", value: 1600, min: 400, max: 2800 })]} onOpen={vi.fn()} compact={compact} />);
      const fills = [...container.querySelectorAll("[data-range-bar] [data-meter-fill]")] as HTMLElement[];
      expect(fills.map((f) => f.style.width)).toEqual(["0%", "50%"]);
      expect(fills[1].style.backgroundSize).toBe("200% 100%");
      unmount();
    }
  });

  it("renderNow replaces the Now cell", () => {
    render(<ActuatorTable rows={[row({})]} onOpen={vi.fn()} renderNow={() => <span>ON</span>} />);
    const cell = screen.getByText("ON").closest("td") as HTMLElement;
    expect(within(cell).getByText("ON")).toBeTruthy();
    expect(screen.queryByText("91")).toBeNull();
  });
});
