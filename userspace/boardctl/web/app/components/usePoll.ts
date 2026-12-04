"use client";

import { useEffect, useState } from "react";

export const POLL_MS = 2000;

/**
 * Fetches a board route on mount, then every `everyMs` (null: only on mount and on `reload`). A 401 leaves
 * for sign-in. Use null for the config: each read decrypts the vault under its file lock.
 */
export function usePoll(url: string, everyMs: number | null = POLL_MS): { data: unknown; stale: boolean; reload: () => void } {
  const [data, setData] = useState<unknown>(null);
  const [stale, setStale] = useState(false);
  const [nonce, setNonce] = useState(0);
  useEffect(() => {
    let alive = true;
    const tick = async () => {
      try {
        const res = await fetch(url, { cache: "no-store" });
        if (res.status === 401) {
          window.location.assign("/signin");
          return;
        }
        const body = (await res.json()) as unknown;
        if (!res.ok || (typeof body === "object" && body !== null && (body as { ok?: unknown }).ok === false)) {
          throw new Error(`status ${res.status}`);
        }
        if (alive) {
          setData(body);
          setStale(false);
        }
      } catch {
        if (alive) setStale(true);
      }
    };
    void tick();
    const id = everyMs === null ? null : setInterval(tick, everyMs);
    return () => {
      alive = false;
      if (id !== null) clearInterval(id);
    };
  }, [url, nonce, everyMs]);
  return { data, stale, reload: () => setNonce((n) => n + 1) };
}
