"use client";

import { useEffect, useState } from "react";

export const POLL_MS = 2000;

/** Polls a board route every 2 s. A 401 leaves for sign-in. `reload` fetches again at once. */
export function usePoll(url: string): { data: unknown; stale: boolean; reload: () => void } {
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
    const id = setInterval(tick, POLL_MS);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, [url, nonce]);
  return { data, stale, reload: () => setNonce((n) => n + 1) };
}
