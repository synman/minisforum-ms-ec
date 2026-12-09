// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import Journal from "@/components/views/Journal";
import { ROUTES, serve } from "./fixtures";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const answer = (status: number, body: unknown = {}) =>
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(body), { status })));

describe("page table: one test per row", () => {
  it("page 6 Journal: the filter hides a row that does not match", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [{ ts: 1, event: "set", key: "ec/pwm1", new: 120 }, { ts: 2, event: "set", key: "nvml/fan0", new: 40 }] } }, []);
    render(<Journal />);
    expect(await screen.findByText(/ec\/pwm1/)).toBeTruthy();
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "fan0" } });
    await waitFor(() => expect(screen.queryByText(/ec\/pwm1/)).toBeNull());
    expect(screen.getByText(/nvml\/fan0/)).toBeTruthy();
  });

  it("page 6 Journal: a reply with no entries array reads journal unavailable", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true } }, []);
    render(<Journal />);
    expect(await screen.findByText("journal unavailable")).toBeTruthy();
  });

  it("page 6 Journal: the newest entry renders above the older one", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [{ ts: 1, event: "set", key: "older/key" }, { ts: 2, event: "set", key: "newer/key" }] } }, []);
    render(<Journal />);
    const newer = await screen.findByText(/newer\/key/);
    const older = screen.getByText(/older\/key/);
    expect(newer.compareDocumentPosition(older) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});

describe("Journal", () => {
  it("shows only the rows the filter matches", async () => {
    answer(200, { ok: true, entries: [{ ts: 1, event: "set", key: "ec/pwm1", new: 120 }, { ts: 2, event: "set", key: "nvml/fan0", new: 40 }] });
    render(<Journal />);
    fireEvent.change(await screen.findByLabelText("Filter"), { target: { value: "nvml" } });
    expect(await screen.findByText(/nvml\/fan0/)).toBeTruthy();
    expect(screen.queryByText(/ec\/pwm1/)).toBeNull();
  });
});

describe("P6 Journal", () => {
  const WRITES = [
    { ts: 1, event: "write", key: "cpu-power/pl1_w", old: 100, new: 100 },
    { ts: 2, event: "write", key: "ec/pwm1", old: 98, new: 77 },
    { ts: 3, event: "set", key: "ec/pwm1", new: 88 },
  ];

  it("hides unchanged writes by default and counts them", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: WRITES } }, []);
    render(<Journal />);
    expect(await screen.findByText("2 of 3 entries · 1 unchanged writes hidden")).toBeTruthy();
    expect(screen.queryByText(/cpu-power\/pl1_w/)).toBeNull();
    fireEvent.click(screen.getByLabelText("Hide unchanged writes"));
    expect(await screen.findByText(/cpu-power\/pl1_w/)).toBeTruthy();
    expect(screen.getByText("3 of 3 entries")).toBeTruthy();
  });

  it("the event buttons filter by kind", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [
      { ts: 1, event: "set", key: "ec/pwm1", new: 88 },
      { ts: 2, event: "write", key: "nvml/fan0", old: 98, new: 77 },
      { ts: 3, event: "trip", reason: "hot" },
    ] } }, []);
    render(<Journal />);
    expect(await screen.findByText(/nvml\/fan0/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "set" }));
    await waitFor(() => expect(screen.queryByText(/nvml\/fan0/)).toBeNull());
    expect(screen.getByText(/ec\/pwm1/)).toBeTruthy();
    expect(screen.queryByText(/\(hot\)/)).toBeNull();
  });

  it("each row carries a coloured event chip", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [
      { ts: 1, event: "set", key: "ec/pwm1", new: 88 },
      { ts: 2, event: "trip", reason: "hot" },
    ] } }, []);
    render(<Journal />);
    const setRow = (await screen.findByText(/ec\/pwm1/)).closest('[role="row"]');
    const tripRow = screen.getByText(/\(hot\)/).closest('[role="row"]');
    expect(setRow?.querySelector(".MuiChip-colorPrimary")).not.toBeNull();
    expect(tripRow?.querySelector(".MuiChip-colorError")).not.toBeNull();
  });

  it("set filter includes clear entries", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [
      { ts: 1, event: "clear", key: "ec/pwm1" },
      { ts: 2, event: "write", key: "nvml/fan0", old: 98, new: 77 },
    ] } }, []);
    render(<Journal />);
    expect(await screen.findByText(/nvml\/fan0/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "set" }));
    await waitFor(() => expect(screen.queryByText(/nvml\/fan0/)).toBeNull());
    expect(screen.getByText(/ec\/pwm1/)).toBeTruthy();
  });

  it("shows the activity strip only when an entry falls in the last 30 minutes", async () => {
    const now = Math.floor(Date.now() / 1000);
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [{ ts: now - 60, event: "set", key: "ec/pwm1", new: 88 }] } }, []);
    const { unmount } = render(<Journal />);
    expect(await screen.findByTestId("spark")).toBeTruthy();
    unmount();
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [{ ts: 1, event: "set", key: "ec/pwm1", new: 88 }] } }, []);
    render(<Journal />);
    expect(await screen.findByText(/ec\/pwm1/)).toBeTruthy();
    expect(screen.queryByTestId("spark")).toBeNull();
  });

  it("colours a changed row's text primary and an unchanged write's secondary", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [
      { ts: 1, event: "write", key: "cpu-power/pl1_w", old: 100, new: 100 },
      { ts: 2, event: "set", key: "ec/pwm1", new: 88 },
    ] } }, []);
    render(<Journal />);
    const changed = await screen.findByText(/ec\/pwm1 →88/);
    expect(getComputedStyle(changed).color).toMatch(/var\(--bc-text-primary\)/);
    fireEvent.click(screen.getByLabelText("Hide unchanged writes"));
    const unchanged = await screen.findByText(/cpu-power\/pl1_w 100→100/);
    expect(getComputedStyle(unchanged).color).toMatch(/var\(--bc-text-secondary\)/);
  });

  it("says showing the newest 500 when more than 500 entries are shown", async () => {
    const entries = Array.from({ length: 501 }, (_, i) => ({ ts: i + 1, event: "set", key: `k/${i}`, new: i }));
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries } }, []);
    render(<Journal />);
    expect(await screen.findByText("showing the newest 500")).toBeTruthy();
  });

  it("shows a loading block before the first journal reply", () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [] } }, []);
    render(<Journal />);
    expect(screen.getByLabelText("loading")).toBeTruthy();
  });

  it("the other event kinds take their chip colours: clear warning, plugin secondary, boot info", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [
      { ts: 1, event: "clear", key: "clr/key" },
      { ts: 2, event: "plugin", name: "plg-name", new: "running" },
      { ts: 3, event: "boot", key: "boot/key" },
    ] } }, []);
    render(<Journal />);
    const rowOf = async (t: RegExp) => (await screen.findByText(t)).closest('[role="row"]') as HTMLElement;
    expect((await rowOf(/clr\/key/)).querySelector(".MuiChip-colorWarning")).not.toBeNull();
    expect((await rowOf(/plg-name/)).querySelector(".MuiChip-colorSecondary")).not.toBeNull();
    expect((await rowOf(/boot\/key/)).querySelector(".MuiChip-colorInfo")).not.toBeNull();
  });

  it("a write takes the default chip colour, not primary", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [{ ts: 1, event: "write", key: "ec/pwm1", old: 98, new: 77 }] } }, []);
    render(<Journal />);
    const row = (await screen.findByText(/ec\/pwm1 98→77/)).closest('[role="row"]') as HTMLElement;
    const chip = row.querySelector(".MuiChip-root") as HTMLElement;
    expect(chip.classList.contains("MuiChip-colorDefault")).toBe(true);
    expect(chip.classList.contains("MuiChip-colorPrimary")).toBe(false);
  });
});
