// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import Alerts from "@/components/views/Alerts";
import Config from "@/components/views/Config";
import { ROUTES, serve } from "./fixtures";
import { SNAP_STATUS } from "../fixtures/snap";
import fixture from "../fixtures/config-fixture.json";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

/** The Config page's routes: the stored live document, the schema, the defaults and a clean check. */
const CFG = {
  ...ROUTES,
  "/api/board/config": { ok: true, doc: fixture.live, expect: "sig-1" },
  "/api/board/config/schema": { ok: true, ...fixture.schema },
  "/api/board/config/defaults": { ok: true, doc: fixture.defaults },
  "/api/board/config/check": { ok: true, faults: [], blocking: [] },
};

describe("config is read once, on mount", () => {
  it("Config fetches the stored config once on mount", async () => {
    const fn = serve(CFG, []);
    render(<Config />);
    await screen.findByRole("tab", { name: "Board control" });
    await new Promise((r) => setTimeout(r, 30));
    const reads = fn.mock.calls.filter((c) => String(c[0]) === "/api/board/config").length;
    expect(reads).toBe(1);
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

  it("page 8 Config: four tabs, and the stored tick in its field", async () => {
    serve(CFG, []);
    render(<Config />);
    await screen.findByRole("tab", { name: "Board control" });
    for (const name of ["Board control", "Policy profiles", "Modules", "Versions and defaults"]) {
      expect(screen.getByRole("tab", { name })).toBeTruthy();
    }
    const tick = document.querySelector("[data-config-path='[\"tick_s\"]']") as HTMLElement;
    expect((within(tick).getByRole("textbox") as HTMLInputElement).value).toBe("5");
  });
});

describe("P6 Config and Alerts", () => {
  it("Config: no entry edits from the defaults", async () => {
    serve({ ...CFG, "/api/board/config": { ok: true, doc: null, expect: null } }, []);
    render(<Config />);
    await screen.findByRole("tab", { name: "Board control" });
    const tick = document.querySelector("[data-config-path='[\"tick_s\"]']") as HTMLElement;
    expect(within(tick).getByText("default")).toBeTruthy();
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
    expect(getComputedStyle(await screen.findByText('"x"')).color).toMatch(/var\(--bc-green\)/);
    expect(getComputedStyle(screen.getByText("5")).color).toMatch(/var\(--bc-amber\)/);
    expect(getComputedStyle(screen.getByText('{"above":90}')).color).toMatch(/var\(--bc-text-primary\)/);
  });

  it("colours the recent trip dot red", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [{ ts: 1, event: "trip", reason: "hot", source: "alerts" }] } }, []);
    render(<Alerts />);
    const dot = (await screen.findByText(/trip \(hot\) alerts$/)).previousElementSibling as HTMLElement;
    expect(getComputedStyle(dot).backgroundColor).toMatch(/var\(--bc-red\)/);
  });

  it("Config: a loading block before the first reply", async () => {
    serve(CFG, []);
    render(<Config />);
    expect(screen.getByLabelText("loading")).toBeTruthy();
  });

  it("colours a faulted plugin's dot amber", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [{ ts: 1, event: "plugin", name: "ecoflow", new: "faulted" }] } }, []);
    render(<Alerts />);
    const dot = (await screen.findByText(/plugin ecoflow →faulted$/)).previousElementSibling as HTMLElement;
    expect(getComputedStyle(dot).backgroundColor).toMatch(/var\(--bc-amber\)/);
  });

  it("Config: a non-object document edits from the defaults", async () => {
    serve({ ...CFG, "/api/board/config": { doc: [1, 2], expect: "e" } }, []);
    render(<Config />);
    expect(await screen.findByRole("tab", { name: "Board control" })).toBeTruthy();
  });
});
