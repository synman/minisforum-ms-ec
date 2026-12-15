// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import Core from "@/components/config/sections/Core";
import { useConfigDraft, type ConfigDraft } from "@/components/config/useConfigDraft";
import { startBound } from "@/lib/config-core";
import { CORE_GROUPS } from "@/lib/config-sections";
import { BUDGET_GROUP } from "@/lib/pages-model";
import { ROUTES, serve, type Routes } from "./fixtures";

const fixture = JSON.parse(
  readFileSync(resolve(process.cwd(), "tests/fixtures/config-fixture.json"), "utf8"),
) as { schema: Record<string, unknown>; defaults: unknown; live: Record<string, unknown> };

const SOCK = "/run/boardctl/boardctl.sock";

let latest: ConfigDraft | null = null;

/** Calls useConfigDraft and renders the Board control tab with the draft it returns. */
function Harness() {
  const draft = useConfigDraft();
  latest = draft;
  return <Core draft={draft} />;
}

function now(): ConfigDraft {
  if (latest === null) throw new Error("the harness has not rendered");
  return latest;
}

afterEach(() => {
  cleanup();
  latest = null;
  vi.unstubAllGlobals();
});

/** The page's routes: the stored document at sig-1, the schema, the defaults and a clean check. */
function pageRoutes(doc: unknown, status: unknown = ROUTES["/api/board/status"]): Routes {
  return {
    ...ROUTES,
    "/api/board/status": status,
    "/api/board/config": { ok: true, doc, expect: "sig-1" },
    "/api/board/config/schema": { ok: true, ...fixture.schema },
    "/api/board/config/defaults": { ok: true, doc: fixture.defaults },
    "/api/board/config/check": { ok: true, faults: [], blocking: [] },
  };
}

async function load(doc: unknown = fixture.live, status: unknown = ROUTES["/api/board/status"]) {
  const writes: string[] = [];
  serve(pageRoutes(doc, status), writes);
  render(<Harness />);
  await waitFor(() => expect(now().loading).toBe(false));
  // The stored document lands one effect after loading clears.
  await waitFor(() => expect(now().base).toEqual(doc));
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

describe("Board control: start-bound line", () => {
  const DEF = "/run/boardctl/boardctl.sock";

  it("SB1 serving value unknown", () => {
    expect(startBound("socket", {}, {}, {}, { socket: DEF })).toEqual({
      chip: "applies at restart",
      text: "The daemon does not report the value it is using.",
    });
  });

  it("SB2 unsaved edit", () => {
    expect(startBound("socket", {}, { socket: "/run/b.sock" }, { serving: { socket: DEF } }, { socket: DEF })).toEqual({
      chip: "applies at restart",
      text: "Takes effect when the daemon next starts.",
    });
  });

  it("SB3 saved and pending", () => {
    const got = startBound("socket", { socket: "/run/b.sock" }, { socket: "/run/b.sock" }, { serving: { socket: DEF } }, { socket: DEF });
    expect(got).toEqual({
      chip: "pending restart",
      text: `Saved: /run/b.sock. In use until the daemon restarts: ${DEF}. Every client must then use the new path.`,
    });
    const wg = startBound("write_group", { write_group: "ops" }, { write_group: "ops" }, { serving: { write_group: "boardctl" } }, { write_group: "boardctl" });
    expect(wg).toEqual({ chip: "pending restart", text: "Saved: ops. In use until the daemon restarts: boardctl." });
  });

  it("SB4 saved equals serving", () => {
    expect(startBound("socket", {}, {}, { serving: { socket: DEF } }, { socket: DEF })).toEqual({ chip: null, text: null });
  });

  it("SB5 restarted and equal again", () => {
    expect(
      startBound("socket", { socket: "/run/b.sock" }, { socket: "/run/b.sock" }, { serving: { socket: "/run/b.sock" } }, { socket: DEF }),
    ).toEqual({ chip: null, text: null });
  });
});

describe("Board control: panels", () => {
  it("managed switch edits only manage", async () => {
    await load();
    const targetsBefore = JSON.stringify((now().doc as Record<string, unknown>).targets);
    fireEvent.click(screen.getByRole("switch", { name: "Managed ec/pwm1" }));
    await waitFor(() => expect(((now().doc as Record<string, unknown>).manage as string[]).includes("ec/pwm1")).toBe(false));
    expect(JSON.stringify((now().doc as Record<string, unknown>).targets)).toBe(targetsBefore);
  });

  it("budget keys switch together", async () => {
    await load();
    fireEvent.click(screen.getByRole("switch", { name: "Managed cpu-power/pl2_w" }));
    await waitFor(() => {
      const manage = (now().doc as Record<string, unknown>).manage as string[];
      for (const key of BUDGET_GROUP) expect(manage).not.toContain(key);
    });
  });

  it("target outside the reported range is not a fault", async () => {
    await load();
    setField(["targets", "ec/pwm1"], "999");
    expect(await screen.findByText("outside the range the device reports")).toBeTruthy();
    expect(now().faults).toEqual([]);
  });

  it("budget inactive notice", async () => {
    await load(fixture.defaults);
    expect(screen.getByText("The power budget is not active: its four keys are not managed.")).toBeTruthy();
  });

  it("shares sum line", async () => {
    await load();
    setField(["split_w", "nvml-gpu/blackwell_power_limit_w"], "200");
    setField(["split_w", "nvml-gpu/ada_power_limit_w"], "80");
    setField(["pl2_max_w"], "170");
    expect(
      await screen.findByText("Blackwell 200 W + Ada 80 W + PL2 up to 170 W = 450 W of the 400 W budget."),
    ).toBeTruthy();
  });

  it("trip add and remove", async () => {
    await load();
    const trips = () => (now().doc as Record<string, unknown>).trips as Record<string, unknown>;
    fireEvent.click(within(wrapperOf(["trips"])).getByRole("button", { name: "Remove" }));
    await waitFor(() => expect("ec/temp_cpu" in trips()).toBe(false));
    const input = screen.getByLabelText("Add a trip");
    fireEvent.change(input, { target: { value: "ec/temp_cpu" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(trips()["ec/temp_cpu"]).toBe(0));
    setField(["trips", "ec/temp_cpu"], "95");
    await waitFor(() => expect(trips()["ec/temp_cpu"]).toBe(95));
    fireEvent.click(within(wrapperOf(["trips"])).getByRole("button", { name: "Remove" }));
    await waitFor(() => expect("ec/temp_cpu" in trips()).toBe(false));
  });

  it("every core key has a control", async () => {
    await load();
    for (const group of CORE_GROUPS) {
      for (const key of group.keys) {
        expect(document.querySelector(`[data-config-path='${JSON.stringify([key])}']`), key).not.toBeNull();
      }
    }
  });
});

/** The Paths and access panel, found by its title. */
function pathsPanel(): HTMLElement {
  const card = screen.getByText("Paths and access").closest(".MuiCard-root");
  if (card === null) throw new Error("no Paths and access panel");
  return card as HTMLElement;
}

describe("Board control: rendered branches", () => {
  const SOCK = "/run/boardctl/boardctl.sock";

  it("start-bound line shows under socket", async () => {
    await load(fixture.live, { ...ROUTES["/api/board/status"] as object, serving: { socket: "/run/other.sock", write_group: "boardctl" } });
    const panel = within(pathsPanel());
    expect(panel.getByText("pending restart")).toBeTruthy();
    expect(panel.getByText(`Saved: ${SOCK}. In use until the daemon restarts: /run/other.sock. Every client must then use the new path.`)).toBeTruthy();
  });

  it("start-bound line shows the write group pending restart", async () => {
    await load(fixture.live, { ...ROUTES["/api/board/status"] as object, serving: { socket: SOCK, write_group: "ops" } });
    expect(within(pathsPanel()).getByText("Saved: boardctl. In use until the daemon restarts: ops.")).toBeTruthy();
  });

  it("no start-bound chip when saved equals serving", async () => {
    await load(fixture.live, { ...ROUTES["/api/board/status"] as object, serving: { socket: SOCK, write_group: "boardctl" } });
    const panel = within(pathsPanel());
    expect(panel.queryByText("pending restart")).toBeNull();
    expect(panel.queryByText("applies at restart")).toBeNull();
  });

  it("an unsaved socket edit shows applies at restart in the panel", async () => {
    await load(fixture.live, { ...ROUTES["/api/board/status"] as object, serving: { socket: SOCK, write_group: "boardctl" } });
    setField(["socket"], "/run/edited.sock");
    expect(await within(pathsPanel()).findByText("Takes effect when the daemon next starts.")).toBeTruthy();
    expect(within(pathsPanel()).getByText("applies at restart")).toBeTruthy();
  });

  it("budget rows show set by the power budget", async () => {
    await load();
    expect(screen.getAllByText("set by the power budget").length).toBe(4);
  });

  it("Read the shares clears split_w and Set the shares restores the zeros", async () => {
    await load();
    fireEvent.click(screen.getByLabelText("Read the shares from the rtx-power files"));
    await waitFor(() => expect((now().doc as Record<string, unknown>).split_w).toBeNull());
    fireEvent.click(screen.getByLabelText("Set the shares here"));
    await waitFor(() => expect((now().doc as Record<string, unknown>).split_w).toEqual({
      "nvml-gpu/blackwell_power_limit_w": 0,
      "nvml-gpu/ada_power_limit_w": 0,
    }));
    expect(screen.getByText("Blackwell")).toBeTruthy();
  });

  it("a split_w fault shows under the share choice", async () => {
    await load({ ...fixture.live, split_w: "bad" });
    const fault = now().faults.find((f) => f.path.length === 1 && f.path[0] === "split_w");
    expect(fault).toBeDefined();
    expect(screen.getByText(fault!.message)).toBeTruthy();
  });

  it("trip Now column shows the live reading", async () => {
    await load();
    expect(within(wrapperOf(["trips"])).getByText("61")).toBeTruthy();
  });

  it("removing an input row drops its key", async () => {
    await load();
    const inputs = () => Object.keys((now().doc as Record<string, Record<string, unknown>>).inputs);
    expect(inputs()).toContain("ec/pwm2");
    fireEvent.click(within(wrapperOf(["inputs"])).getAllByRole("button", { name: "Remove" })[0]);
    await waitFor(() => expect(inputs()).not.toContain("ec/pwm2"));
  });

  it("Add a key appends to manage", async () => {
    await load();
    const input = screen.getAllByLabelText("Add a key")[0];
    fireEvent.change(input, { target: { value: "ec/pwm9" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(((now().doc as Record<string, unknown>).manage as string[])).toContain("ec/pwm9"));
  });
});

