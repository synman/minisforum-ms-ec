// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import Alerts from "@/components/views/Alerts";
import Config from "@/components/views/Config";
import { ROUTES, serve } from "./fixtures";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("config is read once, then only on Reload", () => {
  it("Config fetches on mount and again only when Reload is pressed", async () => {
    const fn = serve(ROUTES, []);
    render(<Config />);
    await screen.findByText(/"budget_w": 400/);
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

  it("page 8 Config: read-only JSON with a Reload button", async () => {
    serve(ROUTES, []);
    render(<Config />);
    expect(await screen.findByText(/"budget_w": 400/)).toBeTruthy();
    expect(screen.getByText("Read-only. Edited only through the CLI.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Reload" })).toBeTruthy();
  });
});
