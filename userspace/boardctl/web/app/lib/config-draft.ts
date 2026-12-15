// The web config draft as a pure reducer (spec §8.4). The draft is a list of edits over the stored document (R10),
// so a stale signature replays the edits on the new document instead of overwriting it.
import { deepEqual, getAt, removeAt, setAt, type Fault, type Path } from "@/lib/config-schema";

export type Edit = { path: Path; op: "set"; value: unknown } | { path: Path; op: "remove" };
export type Phase = "clean" | "changed" | "checking" | "faulted";
export type DraftState = { base: unknown; expect: unknown; edits: Edit[]; server: Fault[] | null; checking: boolean; dropped: Edit[] };
export type DraftEvent =
  | { type: "loaded"; base: unknown; expect: unknown }
  | { type: "edit"; edit: Edit }
  | { type: "replace"; doc: unknown }
  | { type: "discard" }
  | { type: "check_started" }
  | { type: "check_done"; faults: Fault[] }
  | { type: "check_failed" }
  | { type: "saved" };

export const EMPTY_DRAFT: DraftState = { base: {}, expect: null, edits: [], server: null, checking: false, dropped: [] };

type Obj = Record<string, unknown>;

const isObj = (v: unknown): v is Obj => typeof v === "object" && v !== null && !Array.isArray(v);

/** The key two faults share when their JSON path and code match. */
export function faultKey(f: Fault): string {
  return JSON.stringify([f.path, f.code]);
}

function startsWith(path: Path, prefix: Path): boolean {
  return prefix.length <= path.length && prefix.every((seg, i) => path[i] === seg);
}

/** False when a set would reach through a scalar or past a list's end. A missing parent is created, so it is reachable. */
function reachable(doc: unknown, path: Path): boolean {
  let cur: unknown = doc;
  for (const seg of path) {
    if (cur === undefined) return true;
    if (Array.isArray(cur)) {
      const i = Number(seg);
      if (!Number.isInteger(i) || i < 0 || i >= cur.length) return false;
      cur = cur[i];
    } else if (isObj(cur)) {
      cur = cur[seg];
    } else {
      return false;
    }
  }
  return true;
}

/** Applies the edits in order on a copy. An edit that cannot land is returned in `dropped` and not applied. */
export function applyEdits(base: unknown, edits: Edit[]): { doc: unknown; dropped: Edit[] } {
  let doc = base;
  const dropped: Edit[] = [];
  for (const edit of edits) {
    if (edit.op === "remove") {
      if (getAt(doc, edit.path) !== undefined) doc = removeAt(doc, edit.path);
    } else if (reachable(doc, edit.path)) {
      doc = setAt(doc, edit.path, edit.value);
    } else {
      dropped.push(edit);
    }
  }
  return { doc, dropped };
}

/** Drops every edit that changes nothing in the document it sits in, so a field set back to its stored value is clean. */
function pruneNoops(base: unknown, edits: Edit[]): Edit[] {
  let out = edits;
  for (const edit of edits) {
    const { doc, dropped } = applyEdits(base, out);
    if (dropped.includes(edit)) continue;
    const without = out.filter((e) => e !== edit);
    if (deepEqual(doc, applyEdits(base, without).doc)) out = without;
  }
  return out;
}

/** Appends an edit after removing every earlier edit at its path or beneath it, then prunes edits that change nothing. */
export function addEdit(base: unknown, edits: Edit[], edit: Edit): Edit[] {
  return pruneNoops(base, [...edits.filter((e) => !startsWith(e.path, edit.path)), edit]);
}

function diffAt(base: Obj, doc: Obj, prefix: Path): Edit[] {
  const out: Edit[] = [];
  for (const key of Object.keys(doc)) {
    const path = [...prefix, key];
    if (!Object.prototype.hasOwnProperty.call(base, key)) out.push({ path, op: "set", value: doc[key] });
    else if (isObj(base[key]) && isObj(doc[key])) out.push(...diffAt(base[key] as Obj, doc[key] as Obj, path));
    else if (!deepEqual(base[key], doc[key])) out.push({ path, op: "set", value: doc[key] });
  }
  for (const key of Object.keys(base)) {
    if (!Object.prototype.hasOwnProperty.call(doc, key)) out.push({ path: [...prefix, key], op: "remove" });
  }
  return out;
}

/** The edits that turn base into doc: plain objects recurse per key, anything else that differs is one set. */
export function diffEdits(base: unknown, doc: unknown): Edit[] {
  return diffAt(isObj(base) ? base : {}, isObj(doc) ? doc : {}, []);
}

/** The faults whose path and code are not in baseFaults: the ones this draft adds. */
export function blockingOf(faults: Fault[], baseFaults: Fault[]): Fault[] {
  const known = new Set(baseFaults.map(faultKey));
  return faults.filter((f) => !known.has(faultKey(f)));
}

export function phaseOf(state: DraftState, blocking: Fault[]): Phase {
  if (state.checking) return "checking";
  if (state.edits.length === 0) return "clean";
  if (blocking.length > 0) return "faulted";
  return "changed";
}

export function reduceDraft(state: DraftState, event: DraftEvent): DraftState {
  switch (event.type) {
    case "loaded": {
      const { dropped } = applyEdits(event.base, state.edits);
      const kept = state.edits.filter((e) => !dropped.includes(e));
      return { ...state, base: event.base, expect: event.expect, edits: pruneNoops(event.base, kept), server: null, dropped };
    }
    case "edit":
      return { ...state, edits: addEdit(state.base, state.edits, event.edit), server: null, dropped: [] };
    case "replace":
      return { ...state, edits: diffEdits(state.base, event.doc), server: null, dropped: [] };
    case "discard":
    case "saved":
      return { ...state, edits: [], server: null, dropped: [] };
    case "check_started":
      return { ...state, checking: true };
    case "check_done":
      return { ...state, checking: false, server: event.faults };
    case "check_failed":
      return { ...state, checking: false };
  }
}
