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

const statusFetch = (body: unknown) =>
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(body), { status: 200 })));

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

  it("chip colours follow state", async () => {
    statusFetch({
      plugins: { a: { state: "running" } },
      budget: { state: "enforcing" },
      clients: { policy: {}, drift: {} },
      tripped: false,
    });
    render(<Frame user="shell" active="overview">x</Frame>);
    const chip = async (label: string) => (await screen.findByText(label)).closest(".MuiChip-root") as HTMLElement;
    expect((await chip("running 1/1")).className).toContain("MuiChip-colorSuccess");
    expect((await chip("budget — W enforcing")).className).toContain("MuiChip-colorPrimary");
    expect((await chip("policy on")).className).toContain("MuiChip-colorSuccess");
    expect((await chip("drift configured")).className).toContain("MuiChip-colorInfo");
    expect((await chip("no trip")).className).toContain("MuiChip-colorDefault");
  });

  it("a tripped status shows a red tripped chip", async () => {
    statusFetch({ plugins: {}, budget: { state: "ok" }, clients: {}, tripped: true });
    render(<Frame user="shell" active="overview">x</Frame>);
    const chip = (await screen.findByText("tripped")).closest(".MuiChip-root") as HTMLElement;
    expect(chip.className).toContain("MuiChip-colorError");
  });

  it("a tripped chip pulses and a clear chip does not", async () => {
    // jsdom does not resolve emotion animations, so read the rules: an animation declared on the chip's own class.
    const animatedRules = (el: HTMLElement) => {
      const classes = [...el.classList];
      return Array.from(document.styleSheets)
        .flatMap((s) => Array.from(s.cssRules))
        .filter((r) => classes.some((c) => r.cssText.includes(`.${c}`)) && r.cssText.includes("animation:")).length;
    };
    statusFetch({ plugins: {}, budget: { state: "ok" }, clients: {}, tripped: true });
    const { unmount } = render(<Frame user="shell" active="overview">x</Frame>);
    const tripped = (await screen.findByText("tripped")).closest(".MuiChip-root") as HTMLElement;
    expect(animatedRules(tripped)).toBeGreaterThan(0);
    unmount();
    statusFetch({ plugins: {}, budget: { state: "ok" }, clients: {}, tripped: false });
    render(<Frame user="shell" active="overview">x</Frame>);
    const clear = (await screen.findByText("no trip")).closest(".MuiChip-root") as HTMLElement;
    expect(animatedRules(clear)).toBe(0);
  });

  it("every nav entry is a named link", () => {
    render(<Frame user="shell" active="overview">x</Frame>);
    const expected: [string, string][] = [
      ["Overview", "/"], ["Power budget", "/power"], ["Fans and curves", "/fans"], ["GPUs", "/gpus"], ["CPU", "/cpu"],
      ["EcoFlow", "/ecoflow"], ["Plugins", "/plugins"], ["Journal", "/journal"], ["History", "/history"], ["Alerts", "/alerts"], ["Config", "/config"],
    ];
    expect(screen.getAllByRole("link")).toHaveLength(expected.length);
    for (const [name, href] of expected) expect(screen.getByRole("link", { name }).getAttribute("href")).toBe(href);
  });

  it("the drawer paper starts under the 48 px app bar", () => {
    // jsdom does not rank selector specificity, so the paper's own top: 0 wins in getComputedStyle.
    // Read the rule the drawer root emits for its paper instead.
    const { container } = render(<Frame user="shell" active="overview">x</Frame>);
    const docked = container.ownerDocument.querySelector(".MuiDrawer-docked") as HTMLElement;
    const root = docked.className.split(" ").find((c) => c.startsWith("css-"));
    const css = Array.from(document.querySelectorAll("style")).map((e) => e.textContent ?? "").join("\n");
    expect(css).toContain(`.${root} .MuiDrawer-paper{top:48px;height:calc(100% - 48px);`);
  });
});
