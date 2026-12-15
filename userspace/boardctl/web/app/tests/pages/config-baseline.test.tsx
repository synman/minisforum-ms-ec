// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import Baseline from "@/components/config/sections/Baseline";
import { useConfigDraft, type ConfigDraft } from "@/components/config/useConfigDraft";
import { diffEdits } from "@/lib/config-draft";
import { exportName, sortKeys } from "@/lib/config-baseline";
import { ROUTES, serve, type Routes } from "./fixtures";

const fixture = JSON.parse(
  readFileSync(resolve(process.cwd(), "tests/fixtures/config-fixture.json"), "utf8"),
) as { schema: Record<string, unknown>; defaults: Record<string, any>; live: Record<string, any> };

const VERSIONS = "/api/board/config/versions";
const VERSION_ID = "1765771200000-0123456789ab";
const VERSION_TS = 1765771200;
const VERSION_WHEN = "2025-12-14 23:00:00 ET";
const LOADED = "Loaded into your changes. Review and confirm to store it.";

let latest: ConfigDraft | null = null;

/** A JSON file for an import; jsdom's File has no text(), so the test supplies it. */
function jsonFile(text: string): File {
  const file = new File([text], "config.json", { type: "application/json" });
  return Object.assign(file, { text: async () => text });
}

/** The text of a Blob, read the way the browser reads it. */
function readText(blob: Blob): Promise<string> {
  return new Promise((resolveText, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolveText(String(reader.result));
    reader.onerror = () => reject(reader.error);
    reader.readAsText(blob);
  });
}

/** Calls useConfigDraft and renders the Versions and defaults tab with the draft it returns. */
function Harness() {
  const draft = useConfigDraft();
  latest = draft;
  return <Baseline draft={draft} />;
}

function now(): ConfigDraft {
  if (latest === null) throw new Error("the harness has not rendered");
  return latest;
}

afterEach(() => {
  cleanup();
  latest = null;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

/** The page's routes: the stored document at sig-1, the schema, the defaults, a clean check and the version list. */
function pageRoutes(doc: unknown, versions: unknown = { ok: true, versions: [], error: null }): Routes {
  return {
    ...ROUTES,
    "/api/board/config": { ok: true, doc, expect: "sig-1" },
    "/api/board/config/schema": { ok: true, ...fixture.schema },
    "/api/board/config/defaults": { ok: true, doc: fixture.defaults },
    "/api/board/config/check": { ok: true, faults: [], blocking: [] },
    [VERSIONS]: versions,
  };
}

/** Renders the tab on the page's routes. Returns the route object, so a test can change a reply mid-test. */
async function load(doc: unknown = fixture.live, versions?: unknown, extra: Routes = {}) {
  const routes: Routes = { ...pageRoutes(doc, versions), ...extra };
  const writes: string[] = [];
  serve(routes, writes);
  render(<Harness />);
  await waitFor(() => expect(now().loading).toBe(false));
  await waitFor(() => expect(now().base).toEqual(doc));
  return { routes, writes };
}

/** A copy of the live fixture with one key changed. */
function liveWith(edit: (doc: Record<string, any>) => void): Record<string, any> {
  const doc = structuredClone(fixture.live);
  edit(doc);
  return doc;
}

const header = (over: Record<string, unknown> = {}) => ({
  id: VERSION_ID,
  ts: VERSION_TS,
  source: "uid 1000",
  outside: false,
  sig: "sig-0",
  bytes: 2048,
  ...over,
});

/** The reply of a version read, whole, for the id the list shows. */
const versionReply = (doc: unknown) => ({
  ok: true,
  id: VERSION_ID,
  ts: VERSION_TS,
  source: "uid 1000",
  outside: false,
  sig: "sig-0",
  doc,
});

/** The schema title of one client section, by its name. */
function sectionTitle(name: string): string {
  const sections = fixture.schema.sections as { section: string[]; title: string }[];
  const found = sections.find((s) => s.section[0] === "clients" && s.section[1] === name);
  if (found === undefined) throw new Error(`no schema section clients.${name}`);
  return found.title;
}

describe("config versions and defaults tab", () => {
  it("empty list", async () => {
    await load();
    expect(await screen.findByText("No past config is stored yet.")).toBeTruthy();
  });

  it("version rows", async () => {
    const second = { id: "1765771300000-aaaaaaaaaaaa", ts: 1765771300, source: "uid 1000", outside: true, sig: "sig-1", bytes: 1900 };
    await load(fixture.live, { ok: true, versions: [header(), second], error: null });
    expect(await screen.findByText(VERSION_WHEN)).toBeTruthy();
    expect(screen.getByText("2025-12-14 23:01:40 ET")).toBeTruthy();
    expect(screen.getByText("outside the daemon")).toBeTruthy();
    expect(screen.getByText("2048 B")).toBeTruthy();
    expect(screen.getByText("1900 B")).toBeTruthy();
  });

  it("unreadable row has no buttons", async () => {
    await load(fixture.live, { ok: true, versions: [{ id: VERSION_ID, unreadable: true }], error: null });
    expect(await screen.findByText(`${VERSION_ID} unreadable`)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Compare" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Restore" })).toBeNull();
  });

  it("versions error banner", async () => {
    await load(fixture.live, {
      ok: true,
      versions: [],
      error: "config version not saved: No space left on device",
    });
    expect(
      await screen.findByText("Past configs are not being saved: config version not saved: No space left on device"),
    ).toBeTruthy();
  });

  it("failed version read shows its notice", async () => {
    await load(fixture.live, { ok: true, versions: [header()], error: null }, {
      [`${VERSIONS}?id=${VERSION_ID}`]: { ok: false, error: "That version is gone." },
    });
    fireEvent.click(await screen.findByRole("button", { name: "Compare" }));
    await waitFor(() => expect(now().notice).toEqual({ text: "That version is gone.", ok: false }));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("Reload re-reads the version list", async () => {
    const { routes } = await load(fixture.live, { ok: true, versions: [], error: null });
    expect(await screen.findByText("No past config is stored yet.")).toBeTruthy();
    routes[VERSIONS] = { ok: true, versions: [header()], error: null };
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(await screen.findByText(VERSION_WHEN)).toBeTruthy();
  });

  it("compare dialog title names the version and the stored config", async () => {
    await load(fixture.live, { ok: true, versions: [header()], error: null }, {
      [`${VERSIONS}?id=${VERSION_ID}`]: versionReply(fixture.live),
    });
    fireEvent.click(await screen.findByRole("button", { name: "Compare" }));
    expect(await screen.findByText(`Saved ${VERSION_WHEN} compared with the stored config`)).toBeTruthy();
  });

  it("Close closes the compare dialog", async () => {
    await load(fixture.live, { ok: true, versions: [header()], error: null }, {
      [`${VERSIONS}?id=${VERSION_ID}`]: versionReply(fixture.live),
    });
    fireEvent.click(await screen.findByRole("button", { name: "Compare" }));
    expect(await screen.findByRole("dialog")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("compare shows the difference", async () => {
    const versionDoc = liveWith((doc) => {
      doc.tick_s = 1;
    });
    await load(fixture.live, { ok: true, versions: [header()], error: null }, {
      [`${VERSIONS}?id=${VERSION_ID}`]: versionReply(versionDoc),
    });
    fireEvent.click(await screen.findByRole("button", { name: "Compare" }));
    const row = (await screen.findByText("Tick")).closest("tr");
    expect(row).not.toBeNull();
    expect(within(row as HTMLElement).getAllByRole("cell").map((c) => c.textContent)).toEqual(["Tick", "1", "5"]);
  });

  it("restore loads the draft and sends nothing", async () => {
    const versionDoc = liveWith((doc) => {
      doc.tick_s = 1;
    });
    const { writes } = await load(fixture.live, { ok: true, versions: [header()], error: null }, {
      [`${VERSIONS}?id=${VERSION_ID}`]: versionReply(versionDoc),
    });
    fireEvent.click(await screen.findByRole("button", { name: "Restore" }));
    await waitFor(() => expect(now().edits.length).toBeGreaterThan(0));
    expect(now().edits).toEqual(diffEdits(now().base, versionDoc));
    expect(now().notice?.text).toBe("That version is loaded into your changes. Review and confirm to store it.");
    expect(writes).toEqual([]);
  });

  it("reset one group", async () => {
    await load(liveWith((doc) => {
      doc.tick_s = 7;
    }));
    fireEvent.click(screen.getByRole("button", { name: "Reset Daemon to default" }));
    await waitFor(() => expect(now().doc).toMatchObject({ tick_s: fixture.defaults.tick_s }));
    for (const key of ["tick_s", "tick_cap_s", "refresh_s", "vault_check_s", "journal_max_bytes"]) {
      expect((now().doc as Record<string, unknown>)[key]).toEqual(fixture.defaults[key]);
    }
  });

  it("group reset shows the loaded notice", async () => {
    await load();
    fireEvent.click(screen.getByRole("button", { name: "Reset Daemon to default" }));
    await waitFor(() => expect(now().notice).toEqual({ text: LOADED, ok: true }));
  });

  it("section reset restores the section", async () => {
    await load(liveWith((doc) => {
      doc.clients.drift.period_s = 5;
    }));
    fireEvent.click(screen.getByRole("button", { name: `Reset ${sectionTitle("drift")} to default` }));
    await waitFor(() => expect((now().doc as Record<string, any>).clients.drift).toEqual(fixture.defaults.clients.drift));
  });

  it("section reset shows the loaded notice", async () => {
    await load();
    fireEvent.click(screen.getByRole("button", { name: `Reset ${sectionTitle("drift")} to default` }));
    await waitFor(() => expect(now().notice).toEqual({ text: LOADED, ok: true }));
  });

  it("reset everything", async () => {
    const { writes } = await load();
    fireEvent.click(screen.getByRole("button", { name: "Reset everything to the system default" }));
    await waitFor(() => expect(now().doc).toEqual(fixture.defaults));
    expect(writes).toEqual([]);
  });

  it("export names and sorts", async () => {
    expect(exportName(new Date("2026-12-15T05:30:00Z"))).toBe("boardctl-config-20261215-0030.json");
    expect(JSON.stringify(sortKeys({ b: 1, a: { d: 1, c: [{ z: 1, y: 2 }] } }))).toBe(
      '{"a":{"c":[{"y":2,"z":1}],"d":1},"b":1}',
    );
  });

  it("export downloads the stored document with its keys sorted", async () => {
    const doc = liveWith((d) => {
      d.zz_key = 1;
      d.aa_key = { b: 2, a: 1 };
    });
    await load(doc);
    const urlStatics = URL as unknown as Record<string, unknown>;
    const createObjectURL = vi.fn((_blob: Blob) => "blob:test");
    urlStatics.createObjectURL = createObjectURL;
    urlStatics.revokeObjectURL = vi.fn();
    try {
      let downloaded = "";
      vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
        downloaded = this.download;
      });
      fireEvent.click(screen.getByRole("button", { name: "Export" }));
      expect(downloaded).toMatch(/^boardctl-config-\d{8}-\d{4}\.json$/);
      expect(createObjectURL).toHaveBeenCalledTimes(1);
      const text = await readText(createObjectURL.mock.calls[0]?.[0] as Blob);
      expect(text).toBe(JSON.stringify(sortKeys(doc), null, 2));
      expect(text).not.toBe(JSON.stringify(doc, null, 2));
    } finally {
      delete urlStatics.createObjectURL;
      delete urlStatics.revokeObjectURL;
    }
  });

  it("import refuses a non-object", async () => {
    const { writes } = await load();
    const input = document.querySelector("input[type=file]") as HTMLInputElement;
    for (const text of ["[1]", "{"]) {
      fireEvent.change(input, { target: { files: [jsonFile(text)] } });
      await waitFor(() => expect(now().notice?.text).toBe("That file is not a JSON object. Nothing was loaded."));
      expect(now().edits).toEqual([]);
    }
    expect(writes).toEqual([]);
  });

  it("import loads the draft", async () => {
    const doc = liveWith((d) => {
      d.tick_s = 9;
    });
    const { writes } = await load();
    const input = document.querySelector("input[type=file]") as HTMLInputElement;
    fireEvent.change(input, { target: { files: [jsonFile(JSON.stringify(doc))] } });
    await waitFor(() => expect(now().edits).toEqual(diffEdits(now().base, doc)));
    expect(now().notice?.ok).toBe(true);
    expect(writes).toEqual([]);
  });
});
