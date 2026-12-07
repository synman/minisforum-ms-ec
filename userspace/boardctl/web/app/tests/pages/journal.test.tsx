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
