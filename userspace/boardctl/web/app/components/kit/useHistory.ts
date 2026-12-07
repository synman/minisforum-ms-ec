"use client";

import { useEffect, useState } from "react";
import { asObject, finiteNumber, sumIfAll } from "@/lib/board-model";

export type HistoryRow = { t: number; r: Record<string, unknown> };
export type HistoryState = { rows: HistoryRow[]; error: string | null; loaded: boolean };

const MAX_KEYS = 32;

/** History rows for `keys` over the last `windowS` seconds, refetched every `pollMs`. Errors keep the old rows. */
export function useHistory(keys: readonly string[], windowS: number, pollMs = 30_000): HistoryState {
  const sig = keys.join("|");
  const [state, setState] = useState<HistoryState>({ rows: [], error: null, loaded: false });

  useEffect(() => {
    const list = sig === "" ? [] : sig.split("|").slice(0, MAX_KEYS);
    if (list.length === 0) {
      setState({ rows: [], error: null, loaded: true });
      return;
    }
    let live = true;
    const tick = async () => {
      try {
        const r = await fetch("/api/history", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          cache: "no-store",
          body: JSON.stringify({ keys: list, since: Math.floor(Date.now() / 1000) - windowS, limit: 5000 }),
        });
        if (!live) return;
        if (r.status === 401) {
          window.location.assign("/signin");
          return;
        }
        const j = (await r.json()) as { ok?: unknown; rows?: unknown };
        if (!r.ok || j.ok === false || !Array.isArray(j.rows)) {
          setState((cur) => ({ ...cur, error: "history unavailable", loaded: true }));
          return;
        }
        setState({ rows: j.rows as HistoryRow[], error: null, loaded: true });
      } catch {
        if (live) setState((cur) => ({ ...cur, error: "history unavailable", loaded: true }));
      }
    };
    void tick();
    const timer = setInterval(() => void tick(), pollMs);
    return () => {
      live = false;
      clearInterval(timer);
    };
  }, [sig, windowS, pollMs]);

  return state;
}

/** One value per row; a missing or non-numeric value is a gap (null), never 0. */
export function seriesOf(rows: HistoryRow[], key: string): (number | null)[] {
  return rows.map((row) => finiteNumber(asObject(row.r)[key]));
}

/** The per-row sum of `keys`, or null on a row where any of them is missing. */
export function sumSeries(rows: HistoryRow[], keys: readonly string[]): (number | null)[] {
  return rows.map((row) => sumIfAll(keys.map((k) => finiteNumber(asObject(row.r)[k]))));
}
