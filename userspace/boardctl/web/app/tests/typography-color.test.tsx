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
    render(<ThemeProvider theme={theme}><EmptyState text="nothing here" /></ThemeProvider>);
    expect(getComputedStyle(screen.getByText("nothing here")).color).toBe("rgb(148, 163, 184)");
  });
});
