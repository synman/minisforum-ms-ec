// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import Modules from "@/components/config/sections/Modules";
import { useConfigDraft, type ConfigDraft } from "@/components/config/useConfigDraft";
import { ownerTab } from "@/lib/config-sections";
import { leafPaths, type Path } from "@/lib/config-schema";
import { ROUTES, serve, type Routes } from "./fixtures";

const fixture = JSON.parse(
  readFileSync(resolve(process.cwd(), "tests/fixtures/config-fixture.json"), "utf8"),
) as { schema: Record<string, unknown> & { sections: { section: string[]; default: unknown }[] }; defaults: unknown; live: Record<string, any> };

let latest: ConfigDraft | null = null;

/** Calls useConfigDraft and renders the Modules tab with the draft it returns. */
function Harness() {
  const draft = useConfigDraft();
  latest = draft;
  return <Modules draft={draft} />;
}

/** The draft document, typed as a record for the assertions. */
function docNow(): Record<string, any> {
  return now().doc as Record<string, any>;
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
function pageRoutes(doc: unknown): Routes {
  return {
    ...ROUTES,
    "/api/board/config": { ok: true, doc, expect: "sig-1" },
    "/api/board/config/schema": { ok: true, ...fixture.schema },
    "/api/board/config/defaults": { ok: true, doc: fixture.defaults },
    "/api/board/config/check": { ok: true, faults: [], blocking: [] },
  };
}

async function load(doc: unknown = fixture.live) {
  serve(pageRoutes(doc), []);
  const view = render(<Harness />);
  await waitFor(() => expect(now().loading).toBe(false));
  await waitFor(() => expect(now().base).toEqual(doc));
  return view;
}

/** A copy of the live fixture with one top-level or client key removed or replaced. */
function liveWith(edit: (doc: Record<string, any>) => void): Record<string, any> {
  const doc = structuredClone(fixture.live);
  edit(doc);
  return doc;
}

/** The data-config-path values present in the rendered page. */
function wrapperPaths(container: HTMLElement): Path[] {
  return Array.from(container.querySelectorAll("[data-config-path]")).map(
    (el) => JSON.parse(el.getAttribute("data-config-path") ?? "[]") as Path,
  );
}

describe("config modules tab", () => {
  it("alerts absent shows set up", async () => {
    await load(liveWith((doc) => delete doc.clients.alerts));
    expect(screen.getByText("Alerts are not configured, so nothing is sent.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Set up alerts" }));
    expect(docNow()).toMatchObject({ clients: { alerts: { account_id: "", group_id: "", session: "" } } });
    const paths = now().faults.map((f) => JSON.stringify(f.path));
    expect(paths).toContain(JSON.stringify(["clients", "alerts", "account_id"]));
    expect(paths).toContain(JSON.stringify(["clients", "alerts", "group_id"]));
    expect(paths).toContain(JSON.stringify(["clients", "alerts", "session"]));
  });

  it("alerts remove", async () => {
    await load();
    fireEvent.click(screen.getByRole("button", { name: "Remove alerts" }));
    expect(docNow().clients.alerts).toBeUndefined();
  });

  it("alerts bearer caption shown", async () => {
    await load();
    expect(screen.getByText("The Signal bearer stays in the vault and is never shown here.")).toBeTruthy();
  });

  it("drift add and remove a check", async () => {
    await load();
    const before = docNow().clients.drift.checks.length;
    fireEvent.click(screen.getByRole("button", { name: "Add a check" }));
    const checks = docNow().clients.drift.checks;
    expect(checks).toHaveLength(before + 1);
    expect(checks[before]).toEqual({ name: "", path: "", regex: "", expect: "", plugins: [] });
    fireEvent.click(screen.getAllByRole("button", { name: "Remove check" })[0]);
    expect(docNow().clients.drift.checks).toHaveLength(before);
  });

  it("drift absent shows set up", async () => {
    await load(liveWith((doc) => delete doc.clients.drift));
    expect(screen.getByText("No drift checks are configured.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Set up drift checks" }));
    const sectionDefault = fixture.schema.sections.find((s) => s.section[0] === "clients" && s.section[1] === "drift")?.default;
    expect(docNow().clients.drift).toEqual(sectionDefault);
  });

  it("display edits hide_fans and fan_rpm", async () => {
    const { container } = await load();
    const hide = container.querySelector(`[data-config-path='${JSON.stringify(["clients", "ui", "hide_fans"])}'] input`) as HTMLInputElement;
    fireEvent.change(hide, { target: { value: "ec/pwm1" } });
    fireEvent.keyDown(hide, { key: "Enter" });
    expect(docNow().clients.ui.hide_fans).toContain("ec/pwm1");
    expect(container.querySelector(`[data-config-path='${JSON.stringify(["clients", "ui", "fan_rpm"])}']`)).toBeTruthy();
  });

  it("terminal dashboard group lists thirteen settings", async () => {
    const { container } = await load();
    const tui = wrapperPaths(container).filter(
      (p) => p.length === 3 && p[0] === "clients" && p[1] === "ui" && String(p[2]).startsWith("tui_"),
    );
    expect(tui).toHaveLength(13);
  });

  it("plugin switch edits enabled", async () => {
    const { container } = await load();
    const wrapper = container.querySelector(`[data-config-path='${JSON.stringify(["plugins", "ec", "enabled"])}']`) as HTMLElement;
    const before = docNow().plugins.ec.enabled === true;
    fireEvent.click(within(wrapper).getByRole("switch", { hidden: true }));
    expect(docNow().plugins.ec.enabled).toBe(!before);
  });

  it("plugin with a schema shows its fields", async () => {
    const { container } = await load();
    expect(wrapperPaths(container)).toContainEqual(["plugins", "lanes", "lanes"]);
  });

  it("plugin extra keys go to Other fields", async () => {
    await load(liveWith((doc) => { doc.plugins.ec.foo = 1; }));
    const box = screen.getByLabelText("Other fields") as HTMLTextAreaElement;
    expect(box.value).toContain('"foo": 1');
  });

  it("unknown client section gets a JSON box", async () => {
    await load(liveWith((doc) => { doc.clients.mystery = { a: 1 }; }));
    expect(screen.getByText("No schema is installed for this section.")).toBeTruthy();
    expect(screen.getByLabelText("mystery")).toBeTruthy();
  });

  it("no Other sections panel when none", async () => {
    await load();
    expect(screen.queryByText("Other sections")).toBeNull();
    expect(screen.queryByText("No schema is installed for this section.")).toBeNull();
  });

  it("every module path has a control", async () => {
    const { container } = await load();
    const wrappers = wrapperPaths(container);
    const leaves = leafPaths(now().schema!).filter((p) => ownerTab(p) === "modules");
    const statusPlugins = Object.keys((now().status as { plugins?: object }).plugins ?? {});
    const docPlugins = Object.keys(docNow().plugins ?? {});
    const switches: Path[] = [...new Set([...statusPlugins, ...docPlugins])].map((name) => ["plugins", name, "enabled"]);
    const required = [...leaves, ...switches];
    expect(leaves.length).toBeGreaterThan(0);
    for (const path of required) {
      // Exact match: a section-level wrapper must not stand in for one control.
      const has = wrappers.some((w) => w.length === path.length && w.every((seg, i) => seg === path[i]));
      expect(has, JSON.stringify(path)).toBe(true);
    }
  });

  it("drift check card shows all five fields", async () => {
    const { container } = await load();
    for (const key of ["name", "path", "regex", "expect", "plugins"]) {
      expect(wrapperPaths(container)).toContainEqual(["clients", "drift", "checks", 0, key]);
    }
  });

  it("terminal dashboard caption shown", async () => {
    await load();
    expect(
      screen.getByText("These settings change the terminal dashboard only. A setting left at default uses the dashboard's built-in value."),
    ).toBeTruthy();
  });

  it("plugin settings caption shown", async () => {
    await load();
    expect(screen.getByText("A switch here is saved with your other changes. The Plugins page switches at once.")).toBeTruthy();
  });

  it("other fields keeps the described keys", async () => {
    await load(liveWith((doc) => { doc.plugins.ec.enabled = true; doc.plugins.ec.foo = 1; }));
    const box = screen.getByLabelText("Other fields") as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: '{"enabled": false, "foo": 2}' } });
    expect(docNow().plugins.ec.enabled).toBe(true);
    expect(docNow().plugins.ec.foo).toBe(2);
  });

  it("other fields does not override a schema field", async () => {
    const original = fixture.live.plugins.lanes.lanes;
    await load(liveWith((doc) => { doc.plugins.lanes.extra = 1; }));
    const box = screen.getByLabelText("Other fields") as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: JSON.stringify({ lanes: {}, extra: 2 }) } });
    expect(docNow().plugins.lanes.lanes).toEqual(original);
    expect(docNow().plugins.lanes.extra).toBe(2);
  });

  it("other fields reports bad JSON", async () => {
    await load(liveWith((doc) => { doc.plugins.ec.foo = 1; }));
    const box = screen.getByLabelText("Other fields") as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: "{" } });
    expect(screen.getByText("Not valid JSON.")).toBeTruthy();
    expect(docNow().plugins.ec.foo).toBe(1);
  });

  it("plugin summary shows its state", async () => {
    await load();
    const summary = screen.getByText("xe").closest(".MuiAccordionSummary-root") as HTMLElement;
    expect(within(summary).getByText("running")).toBeTruthy();
    const ec = screen.getByText("ec").closest(".MuiAccordionSummary-root") as HTMLElement;
    expect(within(ec).getByText("off")).toBeTruthy();
  });
});
