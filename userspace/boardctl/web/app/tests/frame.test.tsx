// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import Frame from "@/components/Frame";

const nav = vi.hoisted(() => ({ replace: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: nav.replace }) }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  nav.replace.mockReset();
});

const answer = (status: number, body: unknown = {}) =>
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(body), { status })));

const statusFixture = {
  plugins: { "nvml-gpu": { state: "running" }, ec: { state: "running" } },
  budget: {
    state: "on",
    split: {
      "nvml-gpu/blackwell_power_limit_w": 110,
      "nvml-gpu/ada_power_limit_w": 80,
      "cpu-power/pl1_w": 100,
      "cpu-power/pl2_w": 170,
    },
  },
  clients: { policy: {} },
  requests: { "ec/pwm1": { kind: "config" } },
};

const CONFIG = { doc: { budget_w: 400 }, expect: "sig" };

const overviewFetch = (status: unknown, list: unknown, config: unknown = CONFIG) =>
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      new Response(JSON.stringify(url.includes("/status") ? status : url.includes("/config") ? config : list), { status: 200 }),
    ),
  );

describe("Frame", () => {
  it("Sign out posts the logout, then goes to /signin", async () => {
    answer(200, { ok: true });
    render(<Frame user="shell" active="overview">x</Frame>);
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    await vi.waitFor(() => expect(nav.replace).toHaveBeenCalledWith("/signin"));
    const calls = (fetch as unknown as { mock: { calls: [string, RequestInit][] } }).mock.calls;
    expect(calls.filter(([, i]) => i?.method === "POST").map(([u, i]) => `${i?.method} ${u}`)).toEqual(["POST /api/auth/logout"]);
  });

  it("shows policy off on a page inside the Frame when the status has no policy client", async () => {
    overviewFetch({ ...statusFixture, clients: {} }, { readings: {}, actuators: {} });
    render(<Frame user="shell" active="overview">x</Frame>);
    expect(await screen.findByText("policy off")).toBeTruthy();
    expect(screen.queryByText("policy on")).toBeNull();
  });

  it("shows a stale chip in the Frame when the status poll fails", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ ok: false, error: "bridge down" }), { status: 502 })),
    );
    render(<Frame user="shell" active="fans">x</Frame>);
    expect(await screen.findByText("stale")).toBeTruthy();
  });

  it("shows the policy chip and the ET clock caption on a page inside it", async () => {
    overviewFetch(statusFixture, { readings: {}, actuators: {} });
    render(<Frame user="shell" active="overview">x</Frame>);
    expect(await screen.findByText("policy on")).toBeTruthy();
    expect(await screen.findByText(/^— · .+ ET$/)).toBeTruthy();
  });
});
