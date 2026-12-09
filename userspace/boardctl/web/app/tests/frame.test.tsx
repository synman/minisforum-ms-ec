// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider } from "@mui/material/styles";
import Frame from "@/components/Frame";
import { theme } from "@/components/theme";

const nav = vi.hoisted(() => ({ replace: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: nav.replace }) }));

// This runtime's global localStorage is undefined under jsdom, so the nav toggle's storage is an in-memory stand-in.
const memoryStorage = () => {
  const data = new Map<string, string>();
  return {
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => void data.set(key, String(value)),
    removeItem: (key: string) => void data.delete(key),
    clear: () => data.clear(),
  };
};

beforeEach(() => {
  vi.stubGlobal("localStorage", memoryStorage());
});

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

  it("the nav toggle collapses the names and stores 1", () => {
    render(<Frame user="shell" active="overview">x</Frame>);
    fireEvent.click(screen.getByRole("button", { name: "Collapse navigation" }));
    expect(screen.getByRole("button", { name: "Expand navigation" }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.queryByText("Power budget")).toBeNull();
    expect(localStorage.getItem("boardctl.nav.collapsed")).toBe("1");
  });

  it("a stored 1 starts collapsed after mount", async () => {
    localStorage.setItem("boardctl.nav.collapsed", "1");
    render(<Frame user="shell" active="overview">x</Frame>);
    expect(await screen.findByRole("button", { name: "Expand navigation" })).toBeTruthy();
    expect(screen.queryByText("Power budget")).toBeNull();
  });

  it("a stored 0 or any other value starts expanded after mount", async () => {
    for (const stored of ["0", "x"]) {
      localStorage.setItem("boardctl.nav.collapsed", stored);
      const { unmount } = render(<Frame user="shell" active="overview">x</Frame>);
      await new Promise((r) => setTimeout(r, 0));
      expect(screen.getByRole("button", { name: "Collapse navigation" })).toBeTruthy();
      expect(screen.getByText("Power budget")).toBeTruthy();
      unmount();
    }
  });

  it("clicking the collapsed toggle restores the names and stores 0", async () => {
    localStorage.setItem("boardctl.nav.collapsed", "1");
    render(<Frame user="shell" active="overview">x</Frame>);
    fireEvent.click(await screen.findByRole("button", { name: "Expand navigation" }));
    expect(screen.getByText("Power budget")).toBeTruthy();
    expect(localStorage.getItem("boardctl.nav.collapsed")).toBe("0");
  });

  it("every nav entry stays a named link when collapsed", async () => {
    localStorage.setItem("boardctl.nav.collapsed", "1");
    render(<Frame user="shell" active="overview">x</Frame>);
    await screen.findByRole("button", { name: "Expand navigation" });
    const expected: [string, string][] = [
      ["Overview", "/"], ["Power budget", "/power"], ["Fans and curves", "/fans"], ["GPUs", "/gpus"], ["CPU", "/cpu"],
      ["EcoFlow", "/ecoflow"], ["Plugins", "/plugins"], ["Journal", "/journal"], ["History", "/history"], ["Alerts", "/alerts"], ["Config", "/config"],
    ];
    expect(screen.getAllByRole("link")).toHaveLength(expected.length);
    for (const [name, href] of expected) expect(screen.getByRole("link", { name }).getAttribute("href")).toBe(href);
  });

  it("collapsed, the drawer root and paper are 64 px outside any media query", () => {
    localStorage.setItem("boardctl.nav.collapsed", "1");
    const { container } = render(<Frame user="shell" active="overview">x</Frame>);
    const docked = container.ownerDocument.querySelector(".MuiDrawer-docked") as HTMLElement;
    const root = docked.className.split(" ").find((c) => c.startsWith("css-"));
    const css = Array.from(document.querySelectorAll("style")).map((e) => e.textContent ?? "").join("\n");
    // Emitted rules are split on "}", so a rule nested in an @media block keeps its @media prefix in its segment.
    const segments = css.split("}");
    const rootRules = segments.filter((s) => s.includes(`.${root}`));
    expect(rootRules.some((s) => s.includes("width:64px"))).toBe(true);
    expect(rootRules.some((s) => s.includes("220px"))).toBe(false);
    expect(css).toContain(`.${root} .MuiDrawer-paper{top:48px;height:calc(100% - 48px);width:64px;`);
    expect(segments.filter((s) => s.includes(`.${root} .MuiDrawer-paper`)).some((s) => s.includes("@media"))).toBe(false);
  });

  it("collapsed, hovering a nav link shows a tooltip with its label", async () => {
    localStorage.setItem("boardctl.nav.collapsed", "1");
    render(<Frame user="shell" active="overview">x</Frame>);
    await screen.findByRole("button", { name: "Expand navigation" });
    fireEvent.mouseOver(screen.getByRole("link", { name: "Power budget" }));
    expect((await screen.findByRole("tooltip")).textContent).toBe("Power budget");
  });

  it("a storage that throws still lets the toggle flip the label", async () => {
    const broken = () => {
      throw new Error("storage denied");
    };
    vi.stubGlobal("localStorage", { getItem: broken, setItem: broken, removeItem: broken, clear: broken });
    // An exception inside an event listener is reported to the window, not thrown to the caller, so capture it there.
    const thrown: unknown[] = [];
    const onError = (e: ErrorEvent) => thrown.push(e.error);
    window.addEventListener("error", onError);
    try {
      render(<Frame user="shell" active="overview">x</Frame>);
      fireEvent.click(screen.getByRole("button", { name: "Collapse navigation" }));
      expect(screen.getByRole("button", { name: "Expand navigation" })).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "Expand navigation" }));
      expect(screen.getByRole("button", { name: "Collapse navigation" })).toBeTruthy();
      expect(thrown).toEqual([]);
    } finally {
      window.removeEventListener("error", onError);
    }
  });
});

// jsdom has no matchMedia. MUI reads the OS scheme through the deprecated addListener/removeListener pair.
const stubMatchMedia = (dark: boolean) => {
  const query = { matches: dark, media: "(prefers-color-scheme: dark)", addListener: () => {}, removeListener: () => {} };
  vi.stubGlobal("matchMedia", vi.fn(() => query));
};

describe("Frame theme button", () => {
  beforeEach(() => {
    vi.stubGlobal("localStorage", memoryStorage());
    stubMatchMedia(false);
  });

  it("with no ThemeProvider the button shows the system glyph and stays disabled", () => {
    render(<Frame user="shell" active="overview">x</Frame>);
    const button = screen.getByRole("button", { name: "Theme: System. Switch to Light" });
    expect((button as HTMLButtonElement).disabled).toBe(true);
  });

  it("a storage that throws still lets the theme button change the scheme for the session", async () => {
    const broken = () => {
      throw new Error("storage denied");
    };
    vi.stubGlobal("localStorage", { getItem: broken, setItem: broken, removeItem: broken, clear: broken });
    const thrown: unknown[] = [];
    const onError = (e: ErrorEvent) => thrown.push(e.error);
    window.addEventListener("error", onError);
    try {
      render(<ThemeProvider theme={theme} defaultMode="system" modeStorageKey="boardctl.theme.mode"><Frame user="shell" active="overview">x</Frame></ThemeProvider>);
      const button = await screen.findByRole("button", { name: /^Theme: System/ });
      await vi.waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
      fireEvent.click(button);
      expect(await screen.findByRole("button", { name: "Theme: Light. Switch to Dark" })).toBeTruthy();
      expect(document.documentElement.getAttribute("data-mui-color-scheme")).toBe("light");
      expect(thrown).toEqual([]);
    } finally {
      window.removeEventListener("error", onError);
    }
  });
});
