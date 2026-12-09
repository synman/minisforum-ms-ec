import { describe, expect, it } from "vitest";
import { SCHEME } from "@/lib/tokens";

// WCAG 2.x contrast of the light scheme, using the pairs of spec section 3. Text floor 4.5:1, marks 3:1.
const L = SCHEME.light;
type Token = keyof typeof L;

const channels = (hex: string): number[] => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16));
const linear = (c: number) => {
  const s = c / 255;
  return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
};
const luminance = (rgb: number[]) => 0.2126 * linear(rgb[0]) + 0.7152 * linear(rgb[1]) + 0.0722 * linear(rgb[2]);
const ratio = (a: number[], b: number[]) => {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};

// A token is a hex or an rgba(r,g,b,a) literal. Composite it over an opaque surface and round each channel to 8 bits, as the browser paints it.
const composite = (fg: string, bg: number[]): number[] => {
  const m = /^rgba\((\d+),(\d+),(\d+),([\d.]+)\)$/.exec(fg);
  const [rgb, alpha] = m ? [[+m[1], +m[2], +m[3]], +m[4]] : [channels(fg), 1];
  return rgb.map((c, i) => Math.round(c * alpha + bg[i] * (1 - alpha)));
};
const tintOver = (c: Token, alpha: number, bg: number[]) =>
  composite(`rgba(${channels(L[c]).join(",")},${alpha})`, bg);
const rgb = (t: Token) => channels(L[t]);
const midpoint = (a: Token, b: Token) => rgb(a).map((c, i) => (c + rgb(b)[i]) / 2);

type Row = { pair: string; ratio: number };
const textRows: Row[] = [];
const markRows: Row[] = [];
const text = (pair: string, fg: number[], bg: number[]) => textRows.push({ pair, ratio: ratio(fg, bg) });
const mark = (pair: string, fg: number[], bg: number[]) => markRows.push({ pair, ratio: ratio(fg, bg) });

const ACCENTS: Token[] = ["cyan", "violet", "green", "amber", "orange", "red", "blue"];
const MARKS: Token[] = [...ACCENTS, "pink", "lilac", "slate", "sun", "idle"];

// Text on surface.
const TEXT_ON: [Token, Token][] = [
  ["text-primary", "surface-base"], ["text-secondary", "surface-base"],
  ["text-primary", "surface-rail"], ["text-secondary", "surface-rail"],
  ["text-primary", "surface-paper"], ["text-secondary", "surface-paper"],
  ["text-primary", "surface-raised"], ["text-secondary", "surface-raised"],
  ["text-disabled", "surface-base"], ["text-disabled", "surface-paper"], ["text-disabled", "surface-raised"],
  ["text-primary", "app-edge"], ["text-secondary", "app-edge"], ["text-primary", "app-mid"], ["text-secondary", "app-mid"],
];
for (const [fg, bg] of TEXT_ON) text(`${fg} on ${bg}`, rgb(fg), rgb(bg));

// Accent text on paper and base, and on its own 16% tint (chip, alert, toggle).
for (const a of ACCENTS) {
  for (const bg of ["surface-paper", "surface-base"] as const) {
    text(`${a} on ${bg}`, rgb(a), rgb(bg));
    text(`${a} on 16% tint over ${bg}`, rgb(a), tintOver(a, 0.16, rgb(bg)));
  }
}
text("text-primary on nav selected", rgb("text-primary"), composite(`rgba(${rgb("cyan")},0.18)`, rgb("surface-rail")));
text("text-secondary on table row hover", rgb("text-secondary"), composite(L["hover-row"], rgb("surface-paper")));
for (const c of ["cyan", "green", "amber", "orange", "red"] as const) {
  text(`text-primary on core tile 22% ${c} tint over paper`, rgb("text-primary"), tintOver(c, 0.22, rgb("surface-paper")));
}
// Text on a solid fill: the gradient button and brand tile, the palette contrastText pairs, and the dark-tone fills.
const ON_FILL: [Token, Token][] = [
  ["on-accent", "cyan"], ["on-accent", "violet"], ["on-accent", "primary-dark"], ["on-accent", "secondary-dark"],
  ["on-secondary", "violet"], ["on-success", "green"], ["on-warning", "amber"], ["on-error", "red"], ["on-info", "blue"],
];
for (const [fg, bg] of ON_FILL) text(`${fg} on ${bg}`, rgb(fg), rgb(bg));

// Marks on paper and on the unfilled track.
for (const m of MARKS) {
  mark(`${m} mark on paper`, rgb(m), rgb("surface-paper"));
  mark(`${m} mark on track`, rgb(m), rgb("surface-track"));
}
mark("text-primary marker on track", rgb("text-primary"), rgb("surface-track"));
for (const a of ["cyan", "violet"] as const) {
  for (const bg of ["app-edge", "app-mid"] as const) mark(`${a} on ${bg}`, rgb(a), rgb(bg));
}
mark("nav selected bar cyan on rail", rgb("cyan"), rgb("surface-rail"));

// Gradients: every stop, and the midpoint between each pair of neighbouring stops, on track and paper.
const GRADIENTS: Record<string, Token[]> = {
  power: ["cyan", "violet"], heat: ["green", "amber", "red"], fan: ["blue", "cyan"],
  battery: ["red", "amber", "green", "green"], solar: ["amber", "sun"], warn: ["amber", "orange"],
  danger: ["orange", "red"], ok: ["green", "cyan"], load: ["green", "amber", "red"],
};
for (const [name, stops] of Object.entries(GRADIENTS)) {
  for (const bg of ["surface-track", "surface-paper"] as const) {
    stops.forEach((s) => mark(`gradient ${name} stop ${s} on ${bg}`, rgb(s), rgb(bg)));
    stops.slice(1).forEach((s, i) => mark(`gradient ${name} midpoint ${stops[i]}-${s} on ${bg}`, midpoint(stops[i], s), rgb(bg)));
  }
}

const failing = (rows: Row[], floor: number) => rows.filter((r) => r.ratio < floor).map((r) => `${r.pair} ${r.ratio.toFixed(2)}`);
const worst = (rows: Row[]) => Math.min(...rows.map((r) => r.ratio));

describe("light scheme contrast (spec section 3)", () => {
  it("every text pair is at least 4.5:1", () => {
    expect(failing(textRows, 4.5)).toEqual([]);
  });

  it("every mark pair is at least 3:1", () => {
    expect(failing(markRows, 3)).toEqual([]);
  });

  it("the worst published rows are reproduced: red text on its 16% tint over base at 4.60, idle on track at 3.31", () => {
    expect(worst(textRows)).toBeCloseTo(4.6, 2);
    expect(worst(markRows)).toBeCloseTo(3.31, 2);
  });
});
