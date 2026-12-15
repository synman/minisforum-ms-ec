"use client";

import { useEffect, useReducer, useState } from "react";
import { EMPTY_DRAFT, applyEdits, blockingOf, faultKey, phaseOf, reduceDraft, type Edit, type Phase } from "@/lib/config-draft";
import { defaultAt, docFaults, schemaOf, type Fault, type Path, type SchemaReply } from "@/lib/config-schema";
import { configOf } from "@/lib/pages-model";
import { usePoll } from "@/components/usePoll";

export type ConfigDraft = {
  loading: boolean; stale: boolean;
  schema: SchemaReply | null; defaultsDoc: unknown; status: unknown; list: unknown;
  base: unknown; expect: unknown; doc: unknown; edits: Edit[]; dropped: Edit[];
  phase: Phase; faults: Fault[]; blocking: Fault[]; baseFaults: Fault[];
  suggestions: { actuators: string[]; readings: string[]; plugins: string[] };
  set(path: Path, value: unknown): void; remove(path: Path): void; reset(path: Path): void;
  replace(doc: unknown): void; discard(): void;
  notice: { text: string; ok: boolean } | null; notify(text: string, ok: boolean): void; clearNotice(): void;
  check(): Promise<boolean>;
  saved(): void; reload(): void;
};

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const keysOf = (v: unknown): string[] => (isObj(v) ? Object.keys(v) : []);

/** The draft of the stored config: edits over it, checked in the browser and by the daemon's check op (spec §8.4). */
export function useConfigDraft(): ConfigDraft {
  const cfg = usePoll("/api/board/config", null);
  const schemaPoll = usePoll("/api/board/config/schema", null);
  const defaultsPoll = usePoll("/api/board/config/defaults", null);
  const status = usePoll("/api/board/status");
  const list = usePoll("/api/board/list");
  const [state, dispatch] = useReducer(reduceDraft, EMPTY_DRAFT);
  const [notice, setNotice] = useState<{ text: string; ok: boolean } | null>(null);

  useEffect(() => {
    if (cfg.data === null) return;
    const stored = configOf(cfg.data);
    dispatch({ type: "loaded", base: isObj(stored.doc) ? stored.doc : {}, expect: stored.expect });
  }, [cfg.data]);

  const schema = schemaOf(schemaPoll.data);
  const defaultsBody = isObj(defaultsPoll.data) ? defaultsPoll.data.doc : undefined;
  const defaultsDoc = isObj(defaultsBody) ? defaultsBody : {};

  const doc = applyEdits(state.base, state.edits).doc;
  const local = schema === null ? [] : docFaults(schema, doc);
  const baseFaults = schema === null ? [] : docFaults(schema, state.base);
  const faults = [...local, ...(state.server ?? [])].filter((f, i, all) => all.findIndex((g) => faultKey(g) === faultKey(f)) === i);
  const blocking = blockingOf(faults, baseFaults);
  const phase = phaseOf(state, blocking);

  const suggestions = {
    actuators: keysOf(isObj(list.data) ? list.data.actuators : undefined),
    readings: keysOf(isObj(list.data) ? list.data.readings : undefined),
    plugins: keysOf(isObj(status.data) ? status.data.plugins : undefined),
  };

  const set = (path: Path, value: unknown) => dispatch({ type: "edit", edit: { path, op: "set", value } });
  const remove = (path: Path) => dispatch({ type: "edit", edit: { path, op: "remove" } });
  const reset = (path: Path) => {
    const d = schema === null ? { has: false, value: undefined } : defaultAt(schema, defaultsDoc, path);
    if (d.has) set(path, d.value);
    else remove(path);
  };
  const notify = (text: string, ok: boolean) => setNotice({ text, ok });

  const check = async (): Promise<boolean> => {
    dispatch({ type: "check_started" });
    let blocking: Fault[];
    try {
      const res = await fetch("/api/board/config/check", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ doc }),
      });
      const body: unknown = await res.json();
      if (!res.ok || !isObj(body) || body.ok === false || !Array.isArray(body.blocking)) throw new Error("check refused");
      blocking = body.blocking as Fault[];
    } catch {
      dispatch({ type: "check_failed" });
      notify("The check could not run. Nothing was sent.", false);
      return false;
    }
    dispatch({ type: "check_done", faults: blocking });
    return blockingOf([...local, ...blocking], baseFaults).length === 0;
  };

  return {
    loading: cfg.data === null || schemaPoll.data === null || defaultsPoll.data === null,
    stale: cfg.stale || schemaPoll.stale || defaultsPoll.stale || status.stale || list.stale,
    schema, defaultsDoc, status: status.data, list: list.data,
    base: state.base, expect: state.expect, doc, edits: state.edits, dropped: state.dropped,
    phase, faults, blocking, baseFaults, suggestions,
    set, remove, reset,
    replace: (next: unknown) => dispatch({ type: "replace", doc: next }),
    discard: () => dispatch({ type: "discard" }),
    notice, notify, clearNotice: () => setNotice(null),
    check,
    saved: () => {
      dispatch({ type: "saved" });
      cfg.reload();
    },
    reload: cfg.reload,
  };
}
