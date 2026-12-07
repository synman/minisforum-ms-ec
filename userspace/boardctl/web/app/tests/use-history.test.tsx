// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { seriesOf, sumSeries, useHistory, type HistoryRow } from "@/components/kit/useHistory";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

describe("useHistory", () => {
  it("posts keys, since = now - windowS and limit 5000", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(Date.UTC(2026, 11, 7, 22, 45, 0));
    const fn = vi.fn(async () => reply({ ok: true, rows: [] }));
    vi.stubGlobal("fetch", fn);
    renderHook(() => useHistory(["a", "b"], 900));
    await waitFor(() => expect(fn).toHaveBeenCalledTimes(1));
    const [url, init] = fn.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/api/history");
    expect(init.method).toBe("POST");
    expect(init.cache).toBe("no-store");
    expect(JSON.parse(String(init.body))).toEqual({ keys: ["a", "b"], since: 1796682600, limit: 5000 });
  });

  it("sends at most 32 keys", async () => {
    const fn = vi.fn(async () => reply({ ok: true, rows: [] }));
    vi.stubGlobal("fetch", fn);
    const keys = Array.from({ length: 40 }, (_, i) => `k${i}`);
    renderHook(() => useHistory(keys, 900));
    await waitFor(() => expect(fn).toHaveBeenCalledTimes(1));
    const body = JSON.parse(String((fn.mock.calls[0] as unknown as [string, RequestInit])[1].body));
    expect(body.keys).toEqual(keys.slice(0, 32));
  });

  it("keeps the old rows and reports an error when a reply is not ok, without throwing", async () => {
    let n = 0;
    vi.stubGlobal("fetch", vi.fn(async () => (n++ === 0 ? reply({ ok: true, rows: [{ t: 1, r: { a: 1 } }] }) : reply({ ok: false }, 500))));
    const { result } = renderHook(() => useHistory(["a"], 900, 20));
    await waitFor(() => expect(result.current.error).toBe("history unavailable"));
    expect(result.current.rows).toEqual([{ t: 1, r: { a: 1 } }]);
    expect(result.current.loaded).toBe(true);
  });

  it("posts nothing when there are no keys", async () => {
    const fn = vi.fn(async () => reply({ ok: true, rows: [] }));
    vi.stubGlobal("fetch", fn);
    const { result } = renderHook(() => useHistory([], 900));
    await waitFor(() => expect(result.current.loaded).toBe(true));
    expect(fn).not.toHaveBeenCalled();
    expect(result.current).toEqual({ rows: [], error: null, loaded: true });
  });

  it("sends the browser to sign-in on a 401", async () => {
    const assign = vi.fn();
    vi.stubGlobal("location", { assign });
    vi.stubGlobal("fetch", vi.fn(async () => reply({ ok: false }, 401)));
    renderHook(() => useHistory(["a"], 900));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("/signin"));
  });
});

describe("seriesOf and sumSeries", () => {
  const rows: HistoryRow[] = [
    { t: 1, r: { a: 1, b: 2 } },
    { t: 2, r: { a: "x", b: 3 } },
    { t: 3, r: { a: 4, b: 5 } },
  ];
  it("charts a missing or non-numeric value as a gap, never as 0", () => {
    expect(seriesOf(rows, "a")).toEqual([1, null, 4]);
  });
  it("sums per row only where every key is numeric", () => {
    expect(sumSeries(rows, ["a", "b"])).toEqual([3, null, 9]);
  });
});
