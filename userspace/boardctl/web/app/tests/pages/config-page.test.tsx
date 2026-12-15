// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import Config from "@/components/views/Config";
import { ROUTES, serve, type Routes } from "./fixtures";

const fixture = JSON.parse(
  readFileSync(resolve(process.cwd(), "tests/fixtures/config-fixture.json"), "utf8"),
) as { schema: Record<string, unknown>; defaults: unknown; live: Record<string, unknown> };

const STALE = { ok: false, error: "the config entry changed since it was read; nothing was written, read it again" };

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

/** The page's routes: the stored live document at sig-1, the schema, the defaults and a clean check. */
function pageRoutes(extra: Routes = {}): Routes {
  return {
    ...ROUTES,
    "/api/board/config": { ok: true, doc: fixture.live, expect: "sig-1" },
    "/api/board/config/schema": { ok: true, ...fixture.schema },
    "/api/board/config/defaults": { ok: true, doc: fixture.defaults },
    "/api/board/config/check": { ok: true, faults: [], blocking: [] },
    ...extra,
  };
}

/** The field wrapper for a config path, found by its data attribute. */
function wrapperOf(path: unknown[]): HTMLElement {
  const el = document.querySelector(`[data-config-path='${JSON.stringify(path)}']`);
  if (el === null) throw new Error(`no field for ${JSON.stringify(path)}`);
  return el as HTMLElement;
}

function setField(path: unknown[], value: string) {
  fireEvent.change(wrapperOf(path).querySelector("input") as HTMLInputElement, { target: { value } });
}

async function loadPage(routes: Routes, writes: string[] = [], writeReply: unknown = { ok: true }) {
  const fn = serve(routes, writes, writeReply);
  render(<Config />);
  await screen.findByRole("tab", { name: "Board control" });
  return fn;
}

const callsTo = (fn: ReturnType<typeof serve>, url: string) => fn.mock.calls.filter((c) => String(c[0]) === url).length;

async function editAndReview(value: string) {
  setField(["tick_s"], value);
  fireEvent.click(screen.getByRole("button", { name: "Review changes" }));
  return screen.findByRole("dialog");
}

describe("Config page: the send table", () => {
  it("S1 previewing: Review sends a check and opens the dialog with the change, and no write", async () => {
    const writes: string[] = [];
    const fn = await loadPage(pageRoutes(), writes);
    const dialog = await editAndReview("2");
    const row = within(dialog).getByText("Tick").closest("tr") as HTMLElement;
    expect(Array.from(row.querySelectorAll("td")).map((c) => c.textContent)).toEqual(["Tick", "5", "2"]);
    expect(callsTo(fn, "/api/board/config/check")).toBe(1);
    expect(writes.length).toBe(0);
  });

  it("S2 sending: Confirm twice sends one config_put with the expect signature", async () => {
    const writes: string[] = [];
    await loadPage(pageRoutes(), writes);
    const dialog = await editAndReview("2");
    const confirm = within(dialog).getByRole("button", { name: "Confirm" });
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    await waitFor(() => expect(writes.length).toBe(1));
    const body = JSON.parse(writes[0]);
    expect(body.op).toBe("config_put");
    expect(body.doc.tick_s).toBe(2);
    expect(body.expect).toBe("sig-1");
  });

  it("S2 guard: two Confirm clicks before React re-renders send one write", async () => {
    const writes: string[] = [];
    const fn = await loadPage(pageRoutes(), writes);
    const dialog = await editAndReview("2");
    const confirm = within(dialog).getByRole("button", { name: "Confirm" });
    const base = fn.getMockImplementation();
    let release!: () => void;
    const gate = new Promise<void>((r) => { release = r; });
    fn.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === "/api/board/write") {
        writes.push(String(init?.body));
        await gate;
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      return base!(input, init);
    });
    act(() => {
      fireEvent.click(confirm);
      fireEvent.click(confirm);
    });
    release();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(writes.length).toBe(1);
  });

  it("S3 sent: the dialog closes, the notice says saved, and the change bar is gone", async () => {
    await loadPage(pageRoutes(), []);
    const dialog = await editAndReview("2");
    fireEvent.click(within(dialog).getByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("Config saved.")).toBeTruthy();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.queryByText("1 change")).toBeNull();
  });

  it("S4 refused: the dialog stays open with the error and the edit is kept", async () => {
    await loadPage(pageRoutes(), [], { ok: false, error: "refused: bad value for tick_s" });
    const dialog = await editAndReview("2");
    fireEvent.click(within(dialog).getByRole("button", { name: "Confirm" }));
    expect(await within(dialog).findByText("Not saved: refused: bad value for tick_s")).toBeTruthy();
    expect(screen.getByText("1 change")).toBeTruthy();
  });

  it("S5 stale signature: the page reloads, keeps the edit, and asks for another review", async () => {
    const routes = pageRoutes();
    const writes: string[] = [];
    await loadPage(routes, writes, STALE);
    const dialog = await editAndReview("2");
    routes["/api/board/config"] = { ok: true, doc: { ...fixture.live, budget_w: 300 }, expect: "sig-2" };
    fireEvent.click(within(dialog).getByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("The config changed since it was read. Your changes are kept. Review them again.")).toBeTruthy();
    expect(wrapperOf(["tick_s"]).querySelector("input")?.value).toBe("2");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Review changes" }));
    const again = await screen.findByRole("dialog");
    expect(within(again).getAllByRole("row").length).toBe(2);
    expect(within(again).getByText("Tick")).toBeTruthy();
  });

  it("S6 cancelled: Cancel sends nothing and the edit stays", async () => {
    const writes: string[] = [];
    await loadPage(pageRoutes(), writes);
    const dialog = await editAndReview("2");
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(writes.length).toBe(0);
    expect(screen.getByText("1 change")).toBeTruthy();
  });

  it("no write before Confirm: edit, discard, edit, review, cancel sends nothing", async () => {
    const writes: string[] = [];
    await loadPage(pageRoutes(), writes);
    setField(["tick_s"], "2");
    setField(["budget_w"], "300");
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Discard" })).toBeNull());
    setField(["tick_s"], "3");
    const dialog = await editAndReview("3");
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(writes.length).toBe(0);
  });
});

describe("Config page: faults and banners", () => {
  it("faults block the review: the bar counts the fault and the message sits under its field", async () => {
    await loadPage(pageRoutes());
    setField(["tick_s"], "0.001");
    const count = await screen.findByText("1 change");
    expect(count.parentElement?.textContent).toContain("1 change · 1 fault");
    expect((screen.getByRole("button", { name: "Review changes" }) as HTMLButtonElement).disabled).toBe(true);
    expect(within(wrapperOf(["tick_s"])).getByText(/must be at least 0.01/)).toBeTruthy();
  });

  it("a daemon-only fault blocks after the check: no dialog, and the message is shown", async () => {
    const fault = { path: ["clients", "drift", "checks", 0, "regex"], code: "format", message: "bad regex here" };
    await loadPage(pageRoutes({ "/api/board/config/check": { ok: true, faults: [fault], blocking: [fault] } }));
    setField(["tick_s"], "2");
    fireEvent.click(screen.getByRole("button", { name: "Review changes" }));
    expect(await screen.findByText("bad regex here")).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("check failure sends nothing", async () => {
    const writes: string[] = [];
    await loadPage(pageRoutes({ "/api/board/config/check": { ok: false, error: "x" } }), writes);
    setField(["tick_s"], "2");
    fireEvent.click(screen.getByRole("button", { name: "Review changes" }));
    expect(await screen.findByText("The check could not run. Nothing was sent.")).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(writes.length).toBe(0);
  });

  it("stored faults are shown and do not block", async () => {
    const doc = { ...fixture.live, clients: { ...(fixture.live.clients as object), ui: { ...(fixture.live.clients as { ui: object }).ui, theme: "dark" } } };
    await loadPage(pageRoutes({ "/api/board/config": { ok: true, doc, expect: "sig-1" } }));
    expect(screen.getByText(/The stored config has 1 fault\. They do not block other changes\./)).toBeTruthy();
    setField(["tick_s"], "2");
    expect(await screen.findByText("1 change")).toBeTruthy();
    expect((screen.getByRole("button", { name: "Review changes" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("skipped schema banner names the file and reason", async () => {
    await loadPage(pageRoutes({ "/api/board/config/schema": { ok: true, ...fixture.schema, skipped: { "x.schema.json": "not JSON" } } }));
    expect(screen.getByText("A schema file could not be read: x.schema.json (not JSON). Its section is not checked.")).toBeTruthy();
  });

  it("four tabs: the four names exist and the first is selected", async () => {
    await loadPage(pageRoutes());
    for (const name of ["Board control", "Policy profiles", "Modules", "Versions and defaults"]) {
      expect(screen.getByRole("tab", { name })).toBeTruthy();
    }
    expect(screen.getByRole("tab", { name: "Board control" }).getAttribute("aria-selected")).toBe("true");
  });

  it("schema unreadable turns editing off", async () => {
    serve(pageRoutes({ "/api/board/config/schema": { ok: false } }), []);
    render(<Config />);
    expect(await screen.findByText("The config schema could not be read, so editing is off.")).toBeTruthy();
    expect(screen.queryByRole("tab", { name: "Board control" })).toBeNull();
  });
});
