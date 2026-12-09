// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import Providers from "@/components/Providers";
import Frame from "@/components/Frame";

const nav = vi.hoisted(() => ({ replace: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: nav.replace }) }));

const KEY = "boardctl.theme.mode";

// This runtime's global localStorage is undefined under jsdom, so the theme storage is an in-memory stand-in.
const memoryStorage = () => {
  const data = new Map<string, string>();
  return {
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => void data.set(key, String(value)),
    removeItem: (key: string) => void data.delete(key),
    clear: () => data.clear(),
  };
};

// The OS scheme is a flag the test flips; MUI subscribes to changes through the deprecated addListener pair.
let osDark = false;
const osListeners = new Set<(e: { matches: boolean }) => void>();
const setOs = (dark: boolean) =>
  act(() => {
    osDark = dark;
    osListeners.forEach((fn) => fn({ matches: dark }));
  });

beforeEach(() => {
  osDark = false;
  osListeners.clear();
  vi.stubGlobal("localStorage", memoryStorage());
  vi.stubGlobal("matchMedia", vi.fn(() => ({
    get matches() {
      return osDark;
    },
    media: "(prefers-color-scheme: dark)",
    addListener: (fn: (e: { matches: boolean }) => void) => osListeners.add(fn),
    removeListener: (fn: (e: { matches: boolean }) => void) => osListeners.delete(fn),
  })));
  vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 503 })));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  document.documentElement.removeAttribute("data-mui-color-scheme");
  nav.replace.mockReset();
});

const mount = () =>
  render(<Providers><Frame user="shell" active="overview">x</Frame></Providers>);
const htmlScheme = () => document.documentElement.getAttribute("data-mui-color-scheme");
// The button's name carries the state, so it is found by prefix and read after mount.
const themeButton = () => screen.getByRole("button", { name: /^Theme:/ });
const mounted = async () => waitFor(() => expect((themeButton() as HTMLButtonElement).disabled).toBe(false));

describe("theme mode (spec section 2.5)", () => {
  it("1. empty storage with the OS dark: html is dark and nothing is stored until a click", async () => {
    setOs(true);
    mount();
    await mounted();
    expect(htmlScheme()).toBe("dark");
    expect(localStorage.getItem(KEY)).toBeNull();
  });

  it("2. a click cycles system, light, dark, system and stores each mode", async () => {
    mount();
    await mounted();
    fireEvent.click(themeButton());
    expect(await screen.findByRole("button", { name: "Theme: Light. Switch to Dark" })).toBeTruthy();
    expect(localStorage.getItem(KEY)).toBe("light");
    expect(htmlScheme()).toBe("light");
    fireEvent.click(themeButton());
    expect(await screen.findByRole("button", { name: "Theme: Dark. Switch to System" })).toBeTruthy();
    expect(localStorage.getItem(KEY)).toBe("dark");
    expect(htmlScheme()).toBe("dark");
    fireEvent.click(themeButton());
    expect(await screen.findByRole("button", { name: /^Theme: System/ })).toBeTruthy();
    expect(localStorage.getItem(KEY)).toBe("system");
    expect(htmlScheme()).toBe("light");
  });

  it("3. a stored dark with the OS light shows dark and the dark glyph after mount", async () => {
    localStorage.setItem(KEY, "dark");
    mount();
    await mounted();
    expect(htmlScheme()).toBe("dark");
    expect(themeButton().getAttribute("aria-label")).toBe("Theme: Dark. Switch to System");
  });

  it("4. on system an OS change re-colours live; on light or dark it changes nothing", async () => {
    mount();
    await mounted();
    expect(htmlScheme()).toBe("light");
    setOs(true);
    await waitFor(() => expect(htmlScheme()).toBe("dark"));

    cleanup();
    localStorage.setItem(KEY, "light");
    setOs(false);
    mount();
    await mounted();
    expect(htmlScheme()).toBe("light");
    setOs(true);
    expect(htmlScheme()).toBe("light");
  });
});

describe("no-flash script", () => {
  it("sets the same <html> attribute the theme's CSS keys on", async () => {
    const { renderToStaticMarkup } = await import("react-dom/server");
    const { default: RootLayout } = await import("@/app/layout");
    const html = renderToStaticMarkup(RootLayout({ children: null }));
    expect(html).toContain('setAttribute("data-mui-color-scheme", colorScheme)');
    expect(html).toContain("boardctl.theme.mode");
  });
});
