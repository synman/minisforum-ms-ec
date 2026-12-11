// @vitest-environment jsdom
// Set on a key the config's manage list does not claim: takeControlBody appends it first, the set follows only
// when that config_put succeeds, and the dialog says so. WriteNotice holds the one notice, bottom-right.
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useMemo } from "react";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import SetDialog from "@/components/SetDialog";
import WriteNotice from "@/components/WriteNotice";
import { useBoardWrite } from "@/components/useBoardWrite";
import type { ActuatorRow } from "@/lib/board-model";
import { isManaged, takeControlBody } from "@/lib/pages-model";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const ROW: ActuatorRow = {
  id: "xe-b70/fan", key: "xe-b70/fan", now: "40", target: "40", stock: "40", range: "0–255",
  source: "manual", min: 0, max: 255, floor: null, unit: "pwm", value: 40,
};

type Write = Record<string, unknown>;

/** Serves the config doc on GET and records each write body; `reply` picks the status and body per write. */
function board(doc: unknown, reply: (write: Write) => [number, unknown] = () => [200, { ok: true }], configStatus = 200) {
  const writes: Write[] = [];
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url === "/api/board/config") return new Response(JSON.stringify({ doc, expect: "E1" }), { status: configStatus });
    const write = JSON.parse(String(init?.body)) as Write;
    writes.push(write);
    const [status, body] = reply(write);
    return new Response(JSON.stringify(body), { status });
  });
  vi.stubGlobal("fetch", fetchMock);
  return { writes, fetchMock };
}

function Probe({ row }: { row: ActuatorRow }) {
  // Memoized as the pages do: a fresh array each render would re-run the refresh effect forever.
  const rows = useMemo(() => [row], [row]);
  const w = useBoardWrite(rows);
  return (
    <>
      <button onClick={() => w.open("set", row)}>open set</button>
      <button onClick={() => w.open("clear", row)}>open clear</button>
      <SetDialog state={w.dialog} onEvent={w.onEvent} />
      <WriteNotice text={w.notice} ok={w.notice === "Sent."} onClose={() => w.setNotice(null)} />
    </>
  );
}

/** Lets the mount-time config read settle, then opens the Set dialog for the row and enters a value. */
async function setValue(fetchMock: ReturnType<typeof board>["fetchMock"], value = "40") {
  await waitFor(() => expect(fetchMock).toHaveBeenCalledWith("/api/board/config", expect.anything()));
  await act(async () => { await new Promise((r) => setTimeout(r, 10)); });
  fireEvent.click(screen.getByRole("button", { name: "open set" }));
  fireEvent.change(screen.getByLabelText("Value"), { target: { value } });
  fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
}

describe("takeControlBody", () => {
  it("appends the key to manage, keeps the order and the other fields, and carries expect", () => {
    const body = takeControlBody({ manage: ["a/x", "b/y"], budget_w: 400 }, "E1", "c/z");
    expect(JSON.parse(body ?? "null")).toEqual({
      op: "config_put", expect: "E1", doc: { manage: ["a/x", "b/y", "c/z"], budget_w: 400 },
    });
  });

  it("returns null when the key is already in manage", () => {
    expect(takeControlBody({ manage: ["a/x", "b/y"] }, "E1", "b/y")).toBeNull();
  });

  it("treats a missing manage as an empty list", () => {
    expect(JSON.parse(takeControlBody({ budget_w: 400 }, "E1", "c/z") ?? "null").doc.manage).toEqual(["c/z"]);
  });

  it("returns null for a doc that is not an object", () => {
    for (const doc of [null, undefined, "config", 5, []]) {
      expect(takeControlBody(doc, "E1", "c/z")).toBeNull();
    }
  });

  it("returns null when manage is present but not a list, rather than dropping it", () => {
    expect(takeControlBody({ manage: "a/x" }, "E1", "c/z")).toBeNull();
  });

  it("appends every missing key of the budget group for a budget key, never one alone", () => {
    const body = takeControlBody({ manage: ["a/x", "cpu-power/pl2_w"] }, "E1", "cpu-power/pl1_w");
    expect(JSON.parse(body ?? "null").doc.manage).toEqual([
      "a/x", "cpu-power/pl2_w", "nvml-gpu/blackwell_power_limit_w", "nvml-gpu/ada_power_limit_w", "cpu-power/pl1_w",
    ]);
  });
});

describe("isManaged", () => {
  it("is true only when manage lists the key", () => {
    expect(isManaged({ manage: ["a/x"] }, "a/x")).toBe(true);
    expect(isManaged({ manage: ["a/x"] }, "a/y")).toBe(false);
  });

  it("is false for a missing or non-list manage and for a non-object doc", () => {
    expect(isManaged({}, "a/x")).toBe(false);
    expect(isManaged({ manage: "a/x" }, "a/x")).toBe(false);
    expect(isManaged(null, "a/x")).toBe(false);
  });

  it("reads a budget key as managed only when all four budget keys are listed", () => {
    const four = ["nvml-gpu/blackwell_power_limit_w", "nvml-gpu/ada_power_limit_w", "cpu-power/pl1_w", "cpu-power/pl2_w"];
    expect(isManaged({ manage: four }, "cpu-power/pl1_w")).toBe(true);
    expect(isManaged({ manage: four.slice(0, 3) }, "cpu-power/pl1_w")).toBe(false);
  });
});

describe("Set on an unmanaged key", () => {
  it("sends config_put that claims the key, then the set", async () => {
    const { writes, fetchMock } = board({ manage: ["other/key"], budget_w: 400 });
    render(<Probe row={ROW} />);
    await setValue(fetchMock);
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes[0]).toMatchObject({ op: "config_put", expect: "E1", doc: { manage: ["other/key", "xe-b70/fan"], budget_w: 400 } });
    expect(writes[1]).toEqual({ op: "set", key: "xe-b70/fan", persist: true, value: 40 });
    // The config is read again, so the next take-control carries a fresh expect.
    await waitFor(() => expect(fetchMock.mock.calls.filter(([url]) => url === "/api/board/config")).toHaveLength(2));
  });

  it("sends no set when the config_put is refused, and shows the error", async () => {
    const { writes, fetchMock } = board({ manage: [] }, (w) => (w.op === "config_put" ? [409, { ok: false, error: "boom" }] : [200, { ok: true }]));
    render(<Probe row={ROW} />);
    await setValue(fetchMock);
    expect(await screen.findByText("Not sent: boom")).toBeTruthy();
    expect(writes.map((w) => w.op)).toEqual(["config_put"]);
  });
});

describe("Set while the config is unknown", () => {
  it("sends only the set when the config read fails, and leaves the daemon to judge it", async () => {
    const { writes, fetchMock } = board(null, undefined, 404);
    render(<Probe row={ROW} />);
    await setValue(fetchMock);
    await waitFor(() => expect(writes).toHaveLength(1));
    await act(async () => { await new Promise((r) => setTimeout(r, 50)); });
    expect(writes).toEqual([{ op: "set", key: "xe-b70/fan", persist: true, value: 40 }]);
  });
});

describe("a stale config_put refusal", () => {
  it("reloads the config, says so, and sends no set", async () => {
    const { writes, fetchMock } = board({ manage: [] }, (w) => (w.op === "config_put" ? [409, { ok: false, error: "config changed since it was read" }] : [200, { ok: true }]));
    render(<Probe row={ROW} />);
    await setValue(fetchMock);
    expect(await screen.findByText("The config changed since it was read. It was reloaded and nothing was written.")).toBeTruthy();
    await waitFor(() => expect(fetchMock.mock.calls.filter(([url]) => url === "/api/board/config")).toHaveLength(2));
    expect(writes.map((w) => w.op)).toEqual(["config_put"]);
  });
});

describe("Set on a managed key", () => {
  it("sends only the set", async () => {
    const { writes, fetchMock } = board({ manage: ["xe-b70/fan"] });
    render(<Probe row={ROW} />);
    await setValue(fetchMock);
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toEqual({ op: "set", key: "xe-b70/fan", persist: true, value: 40 });
  });
});

describe("the Set dialog's take-control line", () => {
  it("names all four budget keys for a budget key outside manage", async () => {
    const budgetRow: ActuatorRow = { ...ROW, id: "cpu-power/pl1_w", key: "cpu-power/pl1_w" };
    const b = board({ manage: [] });
    render(<Probe row={budgetRow} />);
    await waitFor(() => expect(b.fetchMock).toHaveBeenCalledWith("/api/board/config", expect.anything()));
    await act(async () => { await new Promise((r) => setTimeout(r, 10)); });
    fireEvent.click(screen.getByRole("button", { name: "open set" }));
    expect(screen.getByText("Set takes control of the whole packet power budget: nvml-gpu/blackwell_power_limit_w, "
      + "nvml-gpu/ada_power_limit_w, cpu-power/pl1_w, cpu-power/pl2_w.")).toBeTruthy();
    cleanup();
  });

  it("shows for an unmanaged key on a Set, and not for a managed one or a Clear", async () => {
    const unmanaged = board({ manage: [] });
    const { unmount } = render(<Probe row={ROW} />);
    await waitFor(() => expect(unmanaged.fetchMock).toHaveBeenCalledWith("/api/board/config", expect.anything()));
    await act(async () => { await new Promise((r) => setTimeout(r, 10)); });
    fireEvent.click(screen.getByRole("button", { name: "open set" }));
    expect(screen.getByText("Set takes control of xe-b70/fan: it is added to manage first.")).toBeTruthy();
    unmount();
    cleanup();

    board({ manage: ["xe-b70/fan"] });
    render(<Probe row={ROW} />);
    await act(async () => { await new Promise((r) => setTimeout(r, 10)); });
    fireEvent.click(screen.getByRole("button", { name: "open set" }));
    expect(screen.queryByText(/takes control of/)).toBeNull();
    cleanup();

    board({ manage: [] });
    render(<Probe row={ROW} />);
    await act(async () => { await new Promise((r) => setTimeout(r, 10)); });
    fireEvent.click(screen.getByRole("button", { name: "open clear" }));
    expect(screen.queryByText(/takes control of/)).toBeNull();
  });
});

describe("WriteNotice", () => {
  it("shows an error as an alert and does not auto-hide it", () => {
    vi.useFakeTimers();
    const onClose = vi.fn();
    render(<WriteNotice text="Not sent: nope" ok={false} onClose={onClose} />);
    expect(screen.getByRole("alert").textContent).toContain("Not sent: nope");
    act(() => { vi.advanceTimersByTime(60000); });
    expect(onClose).not.toHaveBeenCalled();
  });

  it("shows a success and hides it after 6 s", () => {
    vi.useFakeTimers();
    const onClose = vi.fn();
    render(<WriteNotice text="Sent." ok onClose={onClose} />);
    expect(screen.getByRole("alert").textContent).toContain("Sent.");
    act(() => { vi.advanceTimersByTime(5999); });
    expect(onClose).not.toHaveBeenCalled();
    act(() => { vi.advanceTimersByTime(1); });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("anchors bottom-right, so it shows wherever the user clicked", () => {
    render(<WriteNotice text="Not sent: nope" ok={false} onClose={vi.fn()} />);
    expect(document.querySelector(".MuiSnackbar-anchorOriginBottomRight")).not.toBeNull();
  });
});

describe("every page with a write uses WriteNotice", () => {
  const PAGES = ["components/Overview.tsx", "components/views/Cpu.tsx", "components/views/Gpus.tsx",
    "components/views/Fans.tsx", "components/views/Plugins.tsx", "components/views/Ecoflow.tsx"];
  it.each(PAGES)("%s renders WriteNotice and no inline notice Alert", (page) => {
    const src = readFileSync(join(__dirname, "..", page), "utf8");
    expect(src).toContain("<WriteNotice ");
    expect(src).not.toMatch(/\{notice && <Alert/);
  });
});
