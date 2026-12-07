// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { TimeSeriesChart } from "@/components/kit/TimeSeriesChart";

afterEach(() => cleanup());

const rows = [{ t: 100, r: { a: 1, b: 10 } }, { t: 105, r: { a: 3 } }];
const series = [{ key: "a", label: "A", color: "#4CC9F0" }, { key: "b", label: "B", color: "#9B8CFF" }];
const base = { title: "Draw", unit: " W", series, startS: 100, endS: 105 };

describe("TimeSeriesChart", () => {
  it("plots each series with gaps as null, marks a reference line and shows the legend", () => {
    render(
      <TimeSeriesChart {...base} rows={rows} refLines={[{ y: 400, label: "budget 400 W", color: "#FF5C7A" }]} />,
    );
    const line = screen.getByTestId("line");
    expect(line.getAttribute("data-x")).toBe("[100000,105000]");
    expect(line.getAttribute("data-series")).toBe('[{"label":"A","data":[1,3]},{"label":"B","data":[10,null]}]');
    const ref = screen.getByTestId("refline");
    expect(ref.getAttribute("data-axis")).toBe("y");
    expect(ref.getAttribute("data-value")).toBe("400");
    expect(ref.getAttribute("data-label")).toBe("budget 400 W");
    const items = screen.getAllByTestId("legend-item");
    expect(items.map((i) => i.textContent)).toEqual(["A3 W1–3", "B10 W10–10"]);
  });

  it("with no rows shows the empty text and no chart", () => {
    render(<TimeSeriesChart {...base} rows={[]} />);
    expect(screen.queryByTestId("line")).toBeNull();
    expect(screen.getByText("no rows in this window")).toBeTruthy();
  });

  it("stacked sets nothing in the probe but keeps series order", () => {
    render(<TimeSeriesChart {...base} rows={rows} stacked />);
    expect(screen.getByTestId("line").getAttribute("data-series")).toBe('[{"label":"A","data":[1,3]},{"label":"B","data":[10,null]}]');
  });
});
