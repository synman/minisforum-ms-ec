// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  EMPTY_DRAFT, addEdit, applyEdits, blockingOf, diffEdits, phaseOf, reduceDraft,
  type DraftEvent, type DraftState, type Edit, type Phase,
} from "@/lib/config-draft";
import { docFaults, type Fault, type SchemaReply } from "@/lib/config-schema";
import { useConfigDraft } from "@/components/config/useConfigDraft";
import { LIST, ROUTES, STATUS, serve, type Routes } from "./pages/fixtures";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const fixture = JSON.parse(
  readFileSync(resolve(process.cwd(), "tests/fixtures/config-fixture.json"), "utf8"),
) as { schema: SchemaReply; defaults: Record<string, unknown>; live: Record<string, unknown> };
const schema = fixture.schema;
const live = fixture.live;
const budget = Number(live.budget_w);

const budgetEdit: Edit = { path: ["budget_w"], op: "set", value: budget + 1 };
const setBudget: DraftEvent = { type: "edit", edit: budgetEdit };
const tickFault: Fault = { path: ["tick_s"], code: "min", message: "" };

function start(): DraftState {
  return reduceDraft(EMPTY_DRAFT, { type: "loaded", base: live, expect: "sig-1" });
}

function step(state: DraftState, ...events: DraftEvent[]): DraftState {
  return events.reduce(reduceDraft, state);
}

/** The blocking faults the hook would compute for this state, from the browser's faults and the last server reply. */
function blockingNow(s: DraftState): Fault[] {
  const doc = applyEdits(s.base, s.edits).doc;
  return blockingOf([...docFaults(schema, doc), ...(s.server ?? [])], docFaults(schema, s.base));
}

function phaseNow(s: DraftState): Phase {
  return phaseOf(s, blockingNow(s));
}

describe("draft state table", () => {
  it("D1 loaded, no edits", () => {
    const s = start();
    expect(phaseNow(s)).toBe("clean");
    expect(s.edits).toEqual([]);
  });

  it("D2 an edit that makes the document differ, no blocking fault", () => {
    const s = step(start(), setBudget);
    expect(blockingNow(s)).toEqual([]);
    expect(phaseNow(s)).toBe("changed");
  });

  it("D3 an edit that adds a blocking fault found in the browser", () => {
    const s = step(start(), { type: "edit", edit: { path: ["tick_s"], op: "set", value: 0.001 } });
    expect(blockingNow(s).map((f) => f.code)).toEqual(["min"]);
    expect(phaseNow(s)).toBe("faulted");
  });

  it("D4 check_started", () => {
    const s = step(start(), setBudget, { type: "check_started" });
    expect(phaseNow(s)).toBe("checking");
  });

  it("D5 check_done with no blocking fault", () => {
    const s = step(start(), setBudget, { type: "check_started" }, { type: "check_done", faults: [] });
    expect(s.checking).toBe(false);
    expect(phaseNow(s)).toBe("changed");
  });

  it("D6 check_done with a blocking fault", () => {
    const s = step(start(), setBudget, { type: "check_started" }, { type: "check_done", faults: [tickFault] });
    expect(phaseNow(s)).toBe("faulted");
  });

  it("D7 check_failed", () => {
    const s = step(start(), setBudget, { type: "check_started" }, { type: "check_failed" });
    expect(phaseNow(s)).toBe("changed");
  });

  it("D8 an edit after a check", () => {
    const checked = step(start(), setBudget, { type: "check_started" }, { type: "check_done", faults: [tickFault] });
    const s = step(checked, { type: "edit", edit: { path: ["budget_w"], op: "set", value: budget + 2 } });
    expect(s.server).toBeNull();
    expect(phaseNow(s)).toBe("changed");
  });

  it("D9 an edit that returns the document to the stored one", () => {
    const s = step(start(), setBudget, { type: "edit", edit: { path: ["budget_w"], op: "set", value: budget } });
    expect(s.edits).toEqual([]);
    expect(phaseNow(s)).toBe("clean");
  });

  it("D10 discard", () => {
    const s = step(start(), setBudget, { type: "discard" });
    expect(s.edits).toEqual([]);
    expect(phaseNow(s)).toBe("clean");
  });

  it("D11 replace with a document", () => {
    const withoutTick: Record<string, unknown> = { ...live, budget_w: budget + 1 };
    delete withoutTick.tick_s;
    const changed = step(start(), { type: "replace", doc: withoutTick });
    expect(changed.edits).toEqual([
      { path: ["budget_w"], op: "set", value: budget + 1 },
      { path: ["tick_s"], op: "remove" },
    ]);
    expect(phaseNow(changed)).toBe("changed");
    const faulted = step(start(), { type: "replace", doc: { ...live, tick_s: 0.001 } });
    expect(faulted.edits).toEqual([{ path: ["tick_s"], op: "set", value: 0.001 }]);
    expect(phaseNow(faulted)).toBe("faulted");
  });

  it("D12 loaded with a new base while edits exist", () => {
    const s = step(start(), { type: "edit", edit: { path: ["colour", "x"], op: "set", value: 1 } });
    const reloaded = reduceDraft(s, { type: "loaded", base: { ...live, colour: 5 }, expect: "sig-2" });
    expect(reloaded.dropped.map((e) => e.path)).toEqual([["colour", "x"]]);
    expect(reloaded.edits).toEqual([]);
    const next = reduceDraft(reloaded, setBudget);
    expect(next.dropped).toEqual([]);
  });

  it("D13 a fault that the stored document already has", () => {
    const stored = reduceDraft(EMPTY_DRAFT, { type: "loaded", base: { ...live, tick_s: 0.001 }, expect: "sig-1" });
    const s = step(stored, setBudget);
    expect(blockingNow(s)).toEqual([]);
    expect(phaseNow(s)).toBe("changed");
  });
});

describe("draft reducer events", () => {
  it("loaded drops an edit that the new base already holds", () => {
    const s = step(start(), setBudget);
    const reloaded = reduceDraft(s, { type: "loaded", base: { ...live, budget_w: budget + 1 }, expect: "sig-2" });
    expect(reloaded.edits).toEqual([]);
    expect(reloaded.dropped).toEqual([]);
  });

  it("loaded clears the last server reply", () => {
    const s = step(start(), setBudget, { type: "check_started" }, { type: "check_done", faults: [tickFault] });
    expect(reduceDraft(s, { type: "loaded", base: live, expect: "sig-2" }).server).toBeNull();
  });

  it("replace clears the last server reply", () => {
    const s = step(start(), setBudget, { type: "check_started" }, { type: "check_done", faults: [tickFault] });
    expect(step(s, { type: "replace", doc: live }).server).toBeNull();
  });

  it("saved clears the edits", () => {
    const s = step(start(), setBudget, { type: "saved" });
    expect(s.edits).toEqual([]);
    expect(s.server).toBeNull();
  });
});

describe("draft functions", () => {
  it("applyEdits drops an edit under a scalar parent", () => {
    const edit: Edit = { path: ["tick_s", "x"], op: "set", value: 1 };
    const { doc, dropped } = applyEdits(live, [edit]);
    expect(dropped).toEqual([edit]);
    expect(doc).toEqual(live);
  });

  it("applyEdits creates a missing parent and applies an in-range list index", () => {
    const made = applyEdits({}, [{ path: ["a", "b"], op: "set", value: 1 }]);
    expect(made.doc).toEqual({ a: { b: 1 } });
    expect(made.dropped).toEqual([]);
    const listed = applyEdits({ list: [1, 2] }, [{ path: ["list", 1], op: "set", value: 9 }]);
    expect(listed.doc).toEqual({ list: [1, 9] });
    expect(listed.dropped).toEqual([]);
  });

  it("applyEdits drops a list index past the end, negative or not a number", () => {
    for (const index of [2, -1, "x"]) {
      const edit: Edit = { path: ["list", index], op: "set", value: 3 };
      const { doc, dropped } = applyEdits({ list: [1, 2] }, [edit]);
      expect(dropped).toEqual([edit]);
      expect(doc).toEqual({ list: [1, 2] });
    }
  });

  it("applyEdits removes a present key and leaves an absent one undropped", () => {
    const removed = applyEdits({ a: 1, b: 2 }, [{ path: ["a"], op: "remove" }]);
    expect(removed.doc).toEqual({ b: 2 });
    expect(removed.dropped).toEqual([]);
    const absent = applyEdits({ a: 1 }, [{ path: ["z"], op: "remove" }]);
    expect(absent.doc).toEqual({ a: 1 });
    expect(absent.dropped).toEqual([]);
  });

  it("addEdit replaces an edit beneath the same path", () => {
    const first: Edit = { path: ["colour", "x"], op: "set", value: 1 };
    const second: Edit = { path: ["colour"], op: "set", value: { y: 2 } };
    expect(addEdit(live, addEdit(live, [], first), second)).toEqual([second]);
  });

  it("addEdit keeps an unrelated earlier edit and an earlier edit at a parent path", () => {
    const unrelated: Edit = { path: ["colour"], op: "set", value: 1 };
    expect(addEdit(live, [budgetEdit], unrelated)).toEqual([budgetEdit, unrelated]);
    const parent: Edit = { path: ["colour"], op: "set", value: { y: 2 } };
    const child: Edit = { path: ["colour", "x"], op: "set", value: 1 };
    expect(addEdit(live, [parent], child)).toEqual([parent, child]);
  });

  it("addEdit keeps an edit that applyEdits drops", () => {
    const edit: Edit = { path: ["tick_s", "x"], op: "set", value: 1 };
    expect(addEdit(live, [], edit)).toEqual([edit]);
  });

  it("diffEdits replaces a list whole and removes a missing key", () => {
    expect(diffEdits({ a: [1, 2], b: 1 }, { a: [1, 3] })).toEqual([
      { path: ["a"], op: "set", value: [1, 3] },
      { path: ["b"], op: "remove" },
    ]);
  });

  it("diffEdits recurses per key into two plain objects and sets an added key", () => {
    expect(diffEdits({ a: { b: 1, c: 2 } }, { a: { b: 5, c: 2 } })).toEqual([{ path: ["a", "b"], op: "set", value: 5 }]);
    expect(diffEdits({ a: 1 }, { a: 1, b: 2 })).toEqual([{ path: ["b"], op: "set", value: 2 }]);
  });

  it("blockingOf compares path and code", () => {
    const base: Fault[] = [{ path: ["tick_s"], code: "min", message: "" }];
    const faults: Fault[] = [
      { path: ["tick_s"], code: "min", message: "" },
      { path: ["tick_s"], code: "type", message: "" },
    ];
    expect(blockingOf(faults, base).map((f) => f.code)).toEqual(["type"]);
  });
});

function routes(over: Routes = {}): Routes {
  return {
    ...ROUTES,
    "/api/board/config": { ok: true, doc: live, expect: "sig-1" },
    "/api/board/config/schema": { ok: true, ...fixture.schema },
    "/api/board/config/defaults": { ok: true, doc: fixture.defaults },
    ...over,
  };
}

/** Serves the routes; `answer` may take a URL (a Response, or a pending promise) and returns undefined to fall through. */
function serveWith(
  over: Routes = {},
  answer: (url: string) => Promise<Response> | Response | undefined = () => undefined,
) {
  const inner = serve(routes(over), []);
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => answer(String(input)) ?? inner(input, init)));
  return inner;
}

async function loaded() {
  const hook = renderHook(() => useConfigDraft());
  await waitFor(() => expect(hook.result.current.loading).toBe(false));
  return hook.result;
}

describe("hook", () => {
  it("hook loads and reports clean", async () => {
    serveWith();
    const result = await loaded();
    await waitFor(() => expect(result.current.phase).toBe("clean"));
    expect(result.current.expect).toBe("sig-1");
    expect(result.current.defaultsDoc).toEqual(fixture.defaults);
    expect(result.current.suggestions).toEqual({
      actuators: Object.keys(LIST.actuators),
      readings: Object.keys(LIST.readings),
      plugins: Object.keys(STATUS.plugins),
    });
  });

  it("hook loading is true until config, schema and defaults each answer", async () => {
    for (const url of ["/api/board/config", "/api/board/config/schema", "/api/board/config/defaults"]) {
      serveWith({}, (u) => (u === url ? new Promise<Response>(() => {}) : undefined));
      const hook = renderHook(() => useConfigDraft());
      await act(() => new Promise((done) => setTimeout(done, 20)));
      expect(hook.result.current.loading).toBe(true);
      cleanup();
    }
    serveWith();
    const result = await loaded();
    expect(result.current.loading).toBe(false);
  });

  it("hook is stale when any of the five routes fails", async () => {
    for (const url of ["/api/board/config", "/api/board/config/schema", "/api/board/config/defaults", "/api/board/status", "/api/board/list"]) {
      serveWith({}, (u) => (u === url ? new Response("{}", { status: 500 }) : undefined));
      const hook = renderHook(() => useConfigDraft());
      await waitFor(() => expect(hook.result.current.stale).toBe(true));
      cleanup();
    }
  });

  it("hook check posts the doc", async () => {
    const fn = serve(routes({ "/api/board/config/check": { ok: true, faults: [tickFault], blocking: [tickFault] } }), []);
    const result = await loaded();
    act(() => result.current.set(["tick_s"], 0.001));
    let ok: boolean | undefined;
    await act(async () => {
      ok = await result.current.check();
    });
    expect(ok).toBe(false);
    expect(result.current.phase).toBe("faulted");
    const posts = fn.mock.calls.filter(([url]) => String(url) === "/api/board/config/check");
    expect(posts).toHaveLength(1);
    const init = posts[0][1] as RequestInit;
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({ doc: result.current.doc });
  });

  it("hook check resolves on the daemon's blocking list, not a stored fault", async () => {
    const drift: Fault = { path: ["clients", "drift", "checks", 0, "regex"], code: "format", message: "" };
    const clients = (live.clients ?? {}) as Record<string, unknown>;
    const stored = { ...live, clients: { ...clients, drift: { checks: [{ id: "x", regex: "(a)(b)" }] } } };
    serveWith({
      "/api/board/config": { ok: true, doc: stored, expect: "sig-1" },
      "/api/board/config/check": { ok: true, faults: [drift], blocking: [] },
    });
    const result = await loaded();
    act(() => result.current.set(["budget_w"], budget + 1));
    let ok: boolean | undefined;
    await act(async () => {
      ok = await result.current.check();
    });
    expect(ok).toBe(true);
    expect(result.current.phase).toBe("changed");
  });

  it("hook check refuses a reply it cannot judge and notifies", async () => {
    const refusals: [number, unknown][] = [
      [500, { ok: true, faults: [], blocking: [] }],
      [200, { ok: false, faults: [], blocking: [] }],
      [200, { ok: true, faults: 3 }],
      [200, { ok: true, faults: [], blocking: 3 }],
    ];
    for (const [status, body] of refusals) {
      serveWith({}, (u) => (u === "/api/board/config/check" ? new Response(JSON.stringify(body), { status }) : undefined));
      const result = await loaded();
      act(() => result.current.set(["budget_w"], budget + 1));
      let ok: boolean | undefined;
      await act(async () => {
        ok = await result.current.check();
      });
      expect(ok).toBe(false);
      expect(result.current.notice).toEqual({ text: "The check could not run. Nothing was sent.", ok: false });
      expect(result.current.phase).toBe("changed");
      cleanup();
    }
  });

  it("hook check failure keeps the draft", async () => {
    serveWith({}, (u) => {
      if (u === "/api/board/config/check") throw new TypeError("offline");
      return undefined;
    });
    const result = await loaded();
    act(() => result.current.set(["budget_w"], budget + 1));
    let ok: boolean | undefined;
    await act(async () => {
      ok = await result.current.check();
    });
    expect(ok).toBe(false);
    expect(result.current.phase).toBe("changed");
    expect(result.current.notice).toEqual({ text: "The check could not run. Nothing was sent.", ok: false });
  });

  it("hook keeps a fault the stored document already has out of blocking", async () => {
    serveWith({ "/api/board/config": { ok: true, doc: { ...live, tick_s: 0.001 }, expect: "sig-1" } });
    const result = await loaded();
    await waitFor(() => expect(result.current.baseFaults.map((f) => f.code)).toContain("min"));
    expect(result.current.phase).toBe("clean");
    expect(result.current.blocking).toEqual([]);
    act(() => result.current.set(["budget_w"], budget + 1));
    expect(result.current.phase).toBe("changed");
    expect(result.current.blocking).toEqual([]);
  });

  it("hook de-duplicates a browser fault and a server fault of the same path and code", async () => {
    serveWith({ "/api/board/config/check": { ok: true, faults: [tickFault], blocking: [tickFault] } });
    const result = await loaded();
    act(() => result.current.set(["tick_s"], 0.001));
    await act(async () => {
      await result.current.check();
    });
    expect(result.current.faults).toHaveLength(1);
    expect(result.current.blocking).toHaveLength(1);
  });

  it("hook reset, remove, replace, discard and saved shape the edits", async () => {
    serveWith();
    const result = await loaded();
    act(() => result.current.set(["colour"], 1));
    act(() => result.current.reset(["colour"]));
    expect(Object.keys(result.current.doc as object)).not.toContain("colour");
    expect(result.current.edits).toEqual([]);
    act(() => result.current.set(["tick_s"], 0.5));
    act(() => result.current.reset(["tick_s"]));
    expect((result.current.doc as Record<string, unknown>).tick_s).toEqual(fixture.defaults.tick_s);
    act(() => result.current.discard());
    act(() => result.current.remove(["budget_w"]));
    expect(result.current.edits).toEqual([{ path: ["budget_w"], op: "remove" }]);
    act(() => result.current.replace({ ...live, budget_w: budget + 1 }));
    expect(result.current.edits).toEqual([{ path: ["budget_w"], op: "set", value: budget + 1 }]);
    act(() => result.current.discard());
    expect(result.current.edits).toEqual([]);
    act(() => result.current.set(["budget_w"], budget + 1));
    act(() => result.current.saved());
    expect(result.current.edits).toEqual([]);
  });

  it("hook survives malformed bodies", async () => {
    const bodies: unknown[] = [null, [], "x", 0, { ok: false }, { doc: 3, expect: 4 }];
    for (const body of bodies) {
      serve({
        "/api/board/config": body,
        "/api/board/config/schema": body,
        "/api/board/config/defaults": body,
        "/api/board/status": body,
        "/api/board/list": body,
      }, []);
      const hook = renderHook(() => useConfigDraft());
      await act(() => new Promise((done) => setTimeout(done, 20)));
      expect(hook.result.current.schema).toBeNull();
      expect(hook.result.current.base).toEqual({});
      expect(hook.result.current.defaultsDoc).toEqual({});
      expect(hook.result.current.suggestions).toEqual({ actuators: [], readings: [], plugins: [] });
      expect(hook.result.current.phase).toBe("clean");
      hook.unmount();
    }
  });
});
