// The Modules tab under a real draft, shared by the two config-modules test files. Two files run side by side.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, expect, vi } from "vitest";
import { cleanup, render, waitFor } from "@testing-library/react";
import Modules from "@/components/config/sections/Modules";
import { useConfigDraft, type ConfigDraft } from "@/components/config/useConfigDraft";
import type { Path } from "@/lib/config-schema";
import { ROUTES, serve, type Routes } from "./fixtures";

export const fixture = JSON.parse(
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
export function docNow(): Record<string, any> {
  return now().doc as Record<string, any>;
}

export function now(): ConfigDraft {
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

export async function load(doc: unknown = fixture.live) {
  serve(pageRoutes(doc), []);
  const view = render(<Harness />);
  await waitFor(() => expect(now().loading).toBe(false));
  await waitFor(() => expect(now().base).toEqual(doc));
  return view;
}

/** A copy of the live fixture with one top-level or client key removed or replaced. */
export function liveWith(edit: (doc: Record<string, any>) => void): Record<string, any> {
  const doc = structuredClone(fixture.live);
  edit(doc);
  return doc;
}

/** The data-config-path values present in the rendered page. */
export function wrapperPaths(container: HTMLElement): Path[] {
  return Array.from(container.querySelectorAll("[data-config-path]")).map(
    (el) => JSON.parse(el.getAttribute("data-config-path") ?? "[]") as Path,
  );
}
