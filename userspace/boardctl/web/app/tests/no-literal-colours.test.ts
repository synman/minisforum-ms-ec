import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { describe, expect, it } from "vitest";

// Every colour reaches the page through a token, so the light and dark toggle cannot miss one. The only
// place a colour literal may live is the SCHEME table in lib/tokens.ts, and components/theme.ts is the
// MUI wiring that reads it.
const ROOT = join(__dirname, "..");
const SKIP = new Set(["lib/tokens.ts", "components/theme.ts"]);
const LITERAL = /#[0-9A-Fa-f]{6}\b|\brgba?\(|\bhsla?\(/;

function sources(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return sources(path);
    return /\.tsx?$/.test(name) ? [path] : [];
  });
}

describe("no colour literal outside the token table", () => {
  it("components, app and lib hold no hex, rgb(), rgba(), hsl() or hsla() literal", () => {
    const hits = ["components", "app", "lib"]
      .flatMap((d) => sources(join(ROOT, d)))
      .filter((f) => !SKIP.has(relative(ROOT, f)))
      .flatMap((f) => readFileSync(f, "utf8").split("\n").map((line, i) => ({ f, i: i + 1, line })))
      .filter(({ line }) => LITERAL.test(line))
      .map(({ f, i, line }) => `${relative(ROOT, f)}:${i}: ${line.trim()}`);
    expect(hits).toEqual([]);
  });
});
