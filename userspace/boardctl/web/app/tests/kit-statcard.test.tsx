// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import { StatCard } from "@/components/kit/StatCard";

afterEach(() => cleanup());

describe("StatCard", () => {
  it("shows the value, caption and an arc gauge at its value and max", () => {
    render(<StatCard label="Board draw" value="35 W" caption="of 400 W budget" accent="#4CC9F0" gauge={{ value: 35, max: 400, gradient: "power" }} />);
    const card = within(screen.getByRole("group", { name: "Board draw" }));
    expect(card.getByTestId("stat-value").textContent).toBe("35 W");
    expect(card.getByTestId("stat-caption").textContent).toBe("of 400 W budget");
    expect(card.getByTestId("gauge").getAttribute("data-value")).toBe("35");
    expect(card.getByTestId("gauge").getAttribute("data-max")).toBe("400");
  });

  it("with no gauge renders no gauge", () => {
    render(<StatCard label="Board draw" value="—" caption="of — budget" accent="#4CC9F0" gauge={null} />);
    expect(screen.queryByTestId("gauge")).toBeNull();
  });

  it("a spark with fewer than two values renders no sparkline", () => {
    render(<StatCard label="Board draw" value="5 W" caption="c" accent="#4CC9F0" spark={[5]} />);
    expect(screen.queryByTestId("spark")).toBeNull();
  });

  it("a spark with two values renders a sparkline in the accent colour", () => {
    render(<StatCard label="Board draw" value="5 W" caption="c" accent="#4CC9F0" spark={[5, 6]} />);
    expect(screen.getByTestId("spark").getAttribute("data-color")).toBe("#4CC9F0");
  });
});
