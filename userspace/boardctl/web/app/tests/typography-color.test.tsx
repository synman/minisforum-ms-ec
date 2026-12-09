// @vitest-environment jsdom
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider } from "@mui/material/styles";
import { theme } from "@/components/theme";
import { EmptyState } from "@/components/kit/states";

// MUI 9 Typography only colours a palette name (error, warning) or textPrimary,
// textSecondary and textDisabled. A dotted value such as text.secondary emits no colour.
function sources(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return sources(path);
    return /\.tsx$/.test(name) ? [path] : [];
  });
}

describe("Typography colour props", () => {
  it("no component passes a dotted palette path to a color prop", () => {
    const root = join(__dirname, "..");
    const hits = ["components", "app"].flatMap((d) => sources(join(root, d)))
      .flatMap((f) => readFileSync(f, "utf8").split("\n").map((line, i) => ({ f, i: i + 1, line })))
      .filter(({ line }) => /color="[a-z]+\.[a-z]+"/.test(line))
      .map(({ f, i }) => `${f}:${i}`);
    expect(hits).toEqual([]);
  });

  it("an empty state caption renders in the secondary text colour", () => {
    // Colours are CSS variables now, so jsdom cannot resolve them to rgb: assert the variable and the dark value behind it.
    render(<ThemeProvider theme={theme}><EmptyState text="nothing here" /></ThemeProvider>);
    expect(getComputedStyle(screen.getByText("nothing here")).color).toBe("var(--mui-palette-text-secondary)");
    expect(theme.colorSchemes.dark?.palette.text.secondary).toBe("#94A3B8");
  });
});

describe("tooltip text", () => {
  it("is the primary text token, since MUI's default white is 1.17:1 on the light raised tooltip", async () => {
    const { theme } = await import("@/components/theme");
    const { TEXT } = await import("@/lib/tokens");
    const tooltip = (theme.components?.MuiTooltip?.styleOverrides as { tooltip: { color?: string } }).tooltip;
    expect(tooltip.color).toBe(TEXT.primary);
  });
});
