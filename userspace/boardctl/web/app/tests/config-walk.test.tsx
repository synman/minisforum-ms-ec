// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import type { ReactElement } from "react";
import { resolve } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, waitFor } from "@testing-library/react";
import Core from "@/components/config/sections/Core";
import Policy from "@/components/config/sections/Policy";
import Modules from "@/components/config/sections/Modules";
import { useConfigDraft, type ConfigDraft } from "@/components/config/useConfigDraft";
import { ownerTab, type Tab } from "@/lib/config-sections";
import { leafPaths, type Path, type SchemaReply } from "@/lib/config-schema";
import { ROUTES, serve, type Routes } from "./pages/fixtures";

const fixture = JSON.parse(
  readFileSync(resolve(process.cwd(), "tests/fixtures/config-fixture.json"), "utf8"),
) as { schema: SchemaReply; defaults: unknown; live: Record<string, any> };

const TABS: Record<Exclude<Tab, "baseline">, (props: { draft: ConfigDraft }) => ReactElement> = {
  board: Core,
  policy: Policy,
  modules: Modules,
};

let latest: ConfigDraft | null = null;

/** Calls useConfigDraft and renders one tab with the draft it returns. */
function Harness({ tab }: { tab: Exclude<Tab, "baseline"> }) {
  const draft = useConfigDraft();
  latest = draft;
  const Tab = TABS[tab];
  return <Tab draft={draft} />;
}

afterEach(() => {
  cleanup();
  latest = null;
  vi.unstubAllGlobals();
});

/** The data-config-path values present in a rendered tab. */
function wrapperPaths(container: HTMLElement): Path[] {
  return Array.from(container.querySelectorAll("[data-config-path]")).map(
    (el) => JSON.parse(el.getAttribute("data-config-path") ?? "[]") as Path,
  );
}

/** True when the wrapper's path equals the leaf's path or is a prefix of it; a deeper wrapper does not cover. */
const covers = (wrapper: Path, leaf: Path): boolean =>
  wrapper.length <= leaf.length && wrapper.every((seg, i) => seg === leaf[i]);

/** Every schema leaf that its owning tab does not draw a control for, or that is owned by the baseline tab. */
async function uncoveredLeaves(schema: SchemaReply, doc: Record<string, any>): Promise<Path[]> {
  const uncovered: Path[] = [];
  const leaves = leafPaths(schema);
  for (const tab of ["board", "policy", "modules"] as const) {
    const owned = leaves.filter((leaf) => ownerTab(leaf) === tab);
    if (owned.length === 0) continue;
    const routes: Routes = {
      ...ROUTES,
      "/api/board/config": { ok: true, doc, expect: "sig-1" },
      "/api/board/config/schema": { ok: true, ...schema },
      "/api/board/config/defaults": { ok: true, doc: fixture.defaults },
    };
    serve(routes, []);
    const view = render(<Harness tab={tab} />);
    await waitFor(() => expect(latest?.loading).toBe(false));
    const paths = wrapperPaths(view.container);
    for (const leaf of owned) {
      if (!paths.some((w) => covers(w, leaf))) uncovered.push(leaf);
    }
    view.unmount();
    cleanup();
  }
  for (const leaf of leaves) {
    if (ownerTab(leaf) === "baseline") uncovered.push(leaf);
  }
  return uncovered;
}

describe("config walk", () => {
  it("no key lacks a control", async () => {
    expect(await uncoveredLeaves(fixture.schema, fixture.live)).toEqual([]);
  });

  it("a new core key with no group fails the walk", async () => {
    const core = fixture.schema.core;
    const schema: SchemaReply = {
      ...fixture.schema,
      core: { ...core, fields: { ...(core.fields as Record<string, unknown>), zz: { type: "integer", label: "Zz" } } },
    };
    expect(await uncoveredLeaves(schema, fixture.live)).toContainEqual(["zz"]);
  });
});
