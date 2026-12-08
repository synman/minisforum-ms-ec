// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import Alerts from "@/components/views/Alerts";
import Config from "@/components/views/Config";
import { ROUTES, serve } from "./fixtures";
import { SNAP_STATUS } from "../fixtures/snap";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("config is read once, then only on Reload", () => {
  it("Config fetches on mount and again only when Reload is pressed", async () => {
    const fn = serve(ROUTES, []);
    render(<Config />);
    await waitFor(() => expect(screen.getByLabelText("budget_w")).toBeTruthy());
    expect(screen.getByLabelText("budget_w").textContent).toBe("400");
    await new Promise((r) => setTimeout(r, 2300));
    const reads = () => fn.mock.calls.filter((c) => String(c[0]) === "/api/board/config").length;
    expect(reads()).toBe(1);
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    await waitFor(() => expect(reads()).toBe(2));
  });
});

describe("page table: one test per row", () => {
  it("page 7 Alerts: the rules table lists each rule, and no fixture journal means none in the journal", async () => {
    serve(ROUTES, []);
    render(<Alerts />);
    expect(await screen.findByText("hot")).toBeTruthy();
    expect(screen.getByText('{"above":90}')).toBeTruthy();
    expect(screen.getByText("none in the journal")).toBeTruthy();
  });

  it("page 7 Alerts: lists the trip and faulted-plugin entries under Recent alert events, and leaves out a set", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [
      { ts: 1, event: "trip", reason: "hot", source: "alerts" },
      { ts: 2, event: "set", key: "ec/pwm2", new: 120 },
      { ts: 3, event: "plugin", name: "ecoflow", new: "faulted" },
    ] } }, []);
    render(<Alerts />);
    expect(await screen.findByText("Recent alert events")).toBeTruthy();
    expect(await screen.findByText(/trip \(hot\) alerts$/)).toBeTruthy();
    expect(screen.getByText(/plugin ecoflow →faulted$/)).toBeTruthy();
    expect(screen.queryByText(/ec\/pwm2/)).toBeNull();
  });

  it("page 8 Config: one section per top-level key, whole document in the page", async () => {
    serve(ROUTES, []);
    const { container } = render(<Config />);
    expect(await screen.findByRole("button", { name: /budget_w/ })).toBeTruthy();
    expect(screen.getByRole("button", { name: /clients/ })).toBeTruthy();
    expect(screen.getByLabelText("budget_w").textContent).toBe("400");
    expect(container.textContent).toContain('"profile": "quiet"');
    expect(screen.getByText("Read-only. Edited only through the CLI.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Reload" })).toBeTruthy();
  });
});

describe("P6 Config and Alerts", () => {
  it("Config: no entry reads no config entry", async () => {
    serve({ ...ROUTES, "/api/board/config": { doc: null, expect: null } }, []);
    render(<Config />);
    expect(await screen.findByText("no config entry")).toBeTruthy();
  });

  it("Alerts on the live snapshot clients lists min_gap_s with 300 and period_s with 15", async () => {
    serve({ ...ROUTES, "/api/board/config": { doc: { clients: SNAP_STATUS.clients }, expect: "e" } }, []);
    render(<Alerts />);
    expect(await screen.findByText("min_gap_s")).toBeTruthy();
    expect(screen.getByText("300")).toBeTruthy();
    expect(screen.getByText("period_s")).toBeTruthy();
    expect(screen.getByText("15")).toBeTruthy();
  });

  it("colours a rule value by its JSON type: string green, number amber", async () => {
    serve({ ...ROUTES, "/api/board/config": { doc: { clients: { alerts: { hot: { above: 90 }, label: "x", n: 5 } } }, expect: "e" } }, []);
    render(<Alerts />);
    expect(getComputedStyle(await screen.findByText('"x"')).color).toMatch(/3DDC97|61, 220, 151/i);
    expect(getComputedStyle(screen.getByText("5")).color).toMatch(/FFB454|255, 180, 84/i);
    expect(getComputedStyle(screen.getByText('{"above":90}')).color).toMatch(/E6EDF7|230, 237, 247/i);
  });

  it("colours the recent trip dot red", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [{ ts: 1, event: "trip", reason: "hot", source: "alerts" }] } }, []);
    render(<Alerts />);
    const dot = (await screen.findByText(/trip \(hot\) alerts$/)).previousElementSibling as HTMLElement;
    expect(getComputedStyle(dot).backgroundColor).toMatch(/FF5C7A|255, 92, 122/i);
  });

  it("Config: a loading block before the first reply, and colours the JSON tokens", async () => {
    serve(ROUTES, []);
    const { unmount } = render(<Config />);
    expect(screen.getByLabelText("loading")).toBeTruthy();
    unmount();
    serve(ROUTES, []);
    render(<Config />);
    await screen.findByRole("button", { name: /budget_w/ });
    expect(getComputedStyle(screen.getByLabelText("budget_w").firstElementChild as HTMLElement).color).toMatch(/FFB454|255, 180, 84/i);
    expect(getComputedStyle(within(screen.getByRole("button", { name: /budget_w/ })).getByText("400")).color).toMatch(/FFB454|255, 180, 84/i);
    expect(getComputedStyle(screen.getByLabelText("policy").firstElementChild as HTMLElement).color).toMatch(/4CC9F0|76, 201, 240/i);
  });

  it("colours a faulted plugin's dot amber", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [{ ts: 1, event: "plugin", name: "ecoflow", new: "faulted" }] } }, []);
    render(<Alerts />);
    const dot = (await screen.findByText(/plugin ecoflow →faulted$/)).previousElementSibling as HTMLElement;
    expect(getComputedStyle(dot).backgroundColor).toMatch(/FFB454|255, 180, 84/i);
  });

  it("Config: a key opens by default only when its value is not an object, and clients shows its key count", async () => {
    serve(ROUTES, []);
    render(<Config />);
    const budget = await screen.findByRole("button", { name: /budget_w/ });
    expect(budget.getAttribute("aria-expanded")).toBe("true");
    const clients = screen.getByRole("button", { name: /clients/ });
    expect(clients.textContent).toContain("2 keys");
    expect(clients.getAttribute("aria-expanded")).toBe("false");
  });

  it("Config: a non-object document is one JSON block", async () => {
    serve({ ...ROUTES, "/api/board/config": { doc: [1, 2], expect: "e" } }, []);
    render(<Config />);
    expect(await screen.findByLabelText("config")).toBeTruthy();
    expect(screen.getByLabelText("config").textContent).toBe("[\n  1,\n  2\n]");
  });

  it("JSON strings are green and literals violet", async () => {
    serve({ ...ROUTES, "/api/board/config": { doc: { s: "x", b: true }, expect: "e" } }, []);
    render(<Config />);
    expect(getComputedStyle(within(await screen.findByLabelText("s")).getByText('"x"')).color).toMatch(/3DDC97|61, 220, 151/i);
    expect(getComputedStyle(within(screen.getByLabelText("b")).getByText("true")).color).toMatch(/9B8CFF|155, 140, 255/i);
  });
});
