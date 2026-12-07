// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import Plugins from "@/components/views/Plugins";
import { pluginBody } from "@/lib/pages-model";
import { ROUTES, STATUS, serve } from "./fixtures";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("P6: a plugin switch posts exactly the previewed object", () => {
  it("posts the same string the dialog showed", async () => {
    const writes: string[] = [];
    serve(ROUTES, writes);
    render(<Plugins />);
    fireEvent.click(await screen.findByRole("button", { name: "Turn on" }));
    const previewed = (await screen.findByText(pluginBody("ec", true))).textContent;
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(writes.length).toBe(1));
    expect(writes[0]).toBe(previewed);
    expect(writes[0]).toBe(pluginBody("ec", true));
  });
});

describe("page table: one test per row", () => {
  it("page 5 Plugins: each row shows name, state, keys, error or —, and its switch", async () => {
    serve({ ...ROUTES, "/api/board/status": { ...STATUS, plugins: { ec: { state: "off", error: "boom" }, xe: { state: "running", error: null } } } }, []);
    render(<Plugins />);
    expect(await screen.findByText("boom")).toBeTruthy();
    expect(screen.getByText("ec/pwm1")).toBeTruthy();
    expect(screen.getByText("off")).toBeTruthy();
    expect(screen.getByRole("columnheader", { name: "Switch" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Turn on" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Turn off" })).toBeTruthy();
    expect(screen.getAllByText("—").length).toBeGreaterThan(0);
  });
});
