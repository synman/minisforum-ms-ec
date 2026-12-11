// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import { FanGlyph } from "@/components/kit/FanGlyph";
import { FanTile } from "@/components/kit/FanTile";
import { SparkCell } from "@/components/kit/SparkCell";
import { DriverChip } from "@/components/kit/chips";
import { fanViews } from "@/lib/fan-model";
import { SNAP_LIST, SNAP_STATUS } from "./fixtures/snap";

afterEach(() => cleanup());

const views = fanViews(SNAP_LIST, SNAP_STATUS);
const view = (name: string) => views.find((v) => v.name === name)!;

describe("SparkCell", () => {
  it("drops gaps and draws the finite values", () => {
    render(<SparkCell data={[1, null, 3]} color="#4CC9F0" />);
    const spark = screen.getByTestId("spark");
    expect(spark.getAttribute("data-values")).toBe("[1,3]");
    expect(spark.getAttribute("data-color")).toBe("#4CC9F0");
  });

  it("draws nothing for fewer than two finite values", () => {
    render(<SparkCell data={[5]} color="#4CC9F0" />);
    expect(screen.queryByTestId("spark")).toBeNull();
  });

  it("labels the image history unless a label is given", () => {
    render(<SparkCell data={[1, 2]} color="#4CC9F0" />);
    expect(screen.getByRole("img", { name: "history" })).toBeTruthy();
  });
});

describe("FanGlyph", () => {
  it("spins faster at higher duty, 0.40 s a turn at full duty", () => {
    const { container, rerender } = render(<FanGlyph speedPct={100} color="#4CC9F0" />);
    expect(container.querySelector("g")?.getAttribute("data-seconds")).toBe("0.40");
    rerender(<FanGlyph speedPct={36} color="#4CC9F0" />);
    expect(container.querySelector("g")?.getAttribute("data-seconds")).toBe("1.68");
  });

  it("stands still at zero duty, unknown duty, or when stopped", () => {
    const { container, rerender } = render(<FanGlyph speedPct={0} color="#4CC9F0" />);
    expect(container.querySelector("g")?.getAttribute("data-spinning")).toBe("false");
    rerender(<FanGlyph speedPct={36} stopped color="#4CC9F0" />);
    expect(container.querySelector("g")?.getAttribute("data-spinning")).toBe("false");
  });
});

describe("DriverChip tooltips for the fan driver kinds", () => {
  const tip = (kind: string, label: string, input: string | null = null) => {
    const { unmount } = render(<DriverChip driver={{ kind, label, input }} />);
    const text = screen.getByText(label).closest("[aria-label]")?.getAttribute("aria-label");
    unmount();
    return text;
  };

  it("gives each new kind the tooltip the brief names", () => {
    expect(tip("bios", "BIOS")).toBe("No request: the BIOS drives this fan");
    expect(tip("boardctl", "boardctl: factory table")).toBe("boardctl claims this fan; with no request its plugin's default drives it");
    expect(tip("outside", "outside boardctl: rtx-fan-curve.service")).toBe("Driven by rtx-fan-curve.service, outside boardctl");
    expect(tip("unclaimed", "unclaimed")).toBe("No request and not claimed");
  });

  it("renders no firmware text for any fan driver kind", () => {
    const { container, unmount } = render(
      <>
        <DriverChip driver={{ kind: "bios", label: "BIOS", input: null }} />
        <DriverChip driver={{ kind: "boardctl", label: "boardctl: factory table", input: null }} />
        <DriverChip driver={{ kind: "outside", label: "outside boardctl: ada-fan-curve.service", input: null }} />
        <DriverChip driver={{ kind: "unclaimed", label: "unclaimed", input: null }} />
      </>,
    );
    expect(container.textContent).not.toMatch(/firmware/i);
    unmount();
  });
});

describe("FanTile on the live snapshot", () => {
  it("shows the Blackwell fan with its duty and floor, and no dash or n/a", () => {
    const { container } = render(<FanTile fan={view("Blackwell")} />);
    const tile = within(screen.getByRole("group", { name: "Blackwell" }));
    expect(tile.getByTestId("fan-speed").textContent).toBe("30%");
    expect(tile.getByTestId("fan-sub").textContent).toBe("rpm not read · duty 30%");
    expect(tile.getByText("outside boardctl: rtx-fan-curve.service")).toBeTruthy();
    expect(tile.getByRole("img", { name: "floor 30%" })).toBeTruthy();
    expect(container.textContent).not.toMatch(/—|n\/a/);
  });

  it("shows the CPU Fan rpm, its curve driver, gauge value and operating line", () => {
    render(<FanTile fan={view("CPU Fan")} />);
    const tile = within(screen.getByRole("group", { name: "CPU Fan" }));
    expect(tile.getByTestId("fan-speed").textContent).toBe("2,433 rpm");
    expect(tile.getByText("policy: CPU curve")).toBeTruthy();
    const gauge = tile.getByTestId("gauge");
    expect(gauge.getAttribute("data-value")).toBe("36");
    expect(gauge.getAttribute("data-max")).toBe("100");
    expect(tile.getByText("CPU 49 °C → target 91")).toBeTruthy();
  });

  it("the dense form is one row with no card, history or group", () => {
    render(<FanTile fan={view("SYS Fan 1")} dense />);
    expect(screen.getByText("SYS Fan 1")).toBeTruthy();
    expect(screen.getByText("BIOS")).toBeTruthy();
    expect(screen.queryByRole("group")).toBeNull();
    expect(screen.queryByRole("img", { name: /history/ })).toBeNull();
  });
});
