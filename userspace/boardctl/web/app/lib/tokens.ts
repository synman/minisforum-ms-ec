export const COLOR = {
  cyan: "#4CC9F0", violet: "#9B8CFF", green: "#3DDC97", amber: "#FFB454",
  orange: "#FF8A5C", red: "#FF5C7A", blue: "#5AA9FF", pink: "#F78FB3",
  lilac: "#C2B8FF", slate: "#94A3B8",
} as const;

export const SURFACE = {
  base: "#0A0E14",   // page
  rail: "#0C121C",   // nav drawer
  paper: "#111722",  // cards
  raised: "#172030", // table heads, hovered rows, chips
  track: "#1E2A3D",  // gauge and meter tracks
} as const;

export const TEXT = { primary: "#E6EDF7", secondary: "#94A3B8", disabled: "#5B6B82" } as const;
export const DIVIDER = "rgba(148,163,184,0.16)";

export type Stop = readonly [offsetPct: number, color: string];
export const GRADIENT = {
  power:   [[0, "#4CC9F0"], [100, "#9B8CFF"]],
  heat:    [[0, "#3DDC97"], [55, "#FFB454"], [100, "#FF5C7A"]],
  fan:     [[0, "#5AA9FF"], [100, "#4CC9F0"]],
  battery: [[0, "#FF5C7A"], [25, "#FFB454"], [60, "#3DDC97"], [100, "#3DDC97"]],
  solar:   [[0, "#FFB454"], [100, "#FFE08A"]],
  warn:    [[0, "#FFB454"], [100, "#FF8A5C"]],
  danger:  [[0, "#FF8A5C"], [100, "#FF5C7A"]],
  ok:      [[0, "#3DDC97"], [100, "#4CC9F0"]],
  load:    [[0, "#3DDC97"], [60, "#FFB454"], [100, "#FF5C7A"]],
} as const satisfies Record<string, readonly Stop[]>;
export type GradientName = keyof typeof GRADIENT;

/** "linear-gradient(90deg, #4CC9F0 0%, #9B8CFF 100%)" */
export function cssGradient(name: GradientName, angleDeg = 90): string {
  return `linear-gradient(${angleDeg}deg, ${GRADIENT[name].map(([o, c]) => `${c} ${o}%`).join(", ")})`;
}

export const BACKDROP = {
  page: "radial-gradient(1200px 600px at 85% -10%, rgba(76,201,240,0.10), transparent 60%), radial-gradient(900px 500px at -10% 110%, rgba(155,140,255,0.08), transparent 60%), #0A0E14",
  card: "linear-gradient(180deg, rgba(255,255,255,0.035) 0%, rgba(255,255,255,0) 100%)",
  appBar: "linear-gradient(90deg, #0E1522 0%, #111B2E 50%, #0E1522 100%)",
  navSelected: "linear-gradient(90deg, rgba(76,201,240,0.18) 0%, rgba(76,201,240,0) 100%)",
} as const;

/** One colour per entity, on every page and in every chart. */
export const ENTITY = {
  cpu: COLOR.cyan, blackwell: COLOR.violet, ada: COLOR.green, b70: COLOR.amber,
  board: COLOR.pink, nvme: COLOR.blue, dimm: COLOR.lilac, ecoflow: COLOR.green,
  solar: COLOR.amber, sys1: COLOR.blue, sys2: COLOR.pink, pcie: COLOR.slate,
} as const;

export type TempBand = "cool" | "normal" | "warm" | "hot" | "critical";
/** Display bands only. They are not trip points; the daemon publishes none. */
export function tempBand(c: number): { band: TempBand; color: string } {
  if (c < 45) return { band: "cool", color: COLOR.cyan };
  if (c < 60) return { band: "normal", color: COLOR.green };
  if (c < 75) return { band: "warm", color: COLOR.amber };
  if (c < 85) return { band: "hot", color: COLOR.orange };
  return { band: "critical", color: COLOR.red };
}

export type LoadBand = "low" | "busy" | "high" | "limit";
/** `fraction` is value / limit. */
export function loadBand(fraction: number): { band: LoadBand; color: string; gradient: GradientName } {
  if (fraction < 0.6) return { band: "low", color: COLOR.green, gradient: "load" };
  if (fraction < 0.85) return { band: "busy", color: COLOR.amber, gradient: "load" };
  if (fraction < 0.97) return { band: "high", color: COLOR.orange, gradient: "load" };
  return { band: "limit", color: COLOR.red, gradient: "load" };
}

/** rgba() of a #RRGGBB colour. tint("#3DDC97", 0.16) === "rgba(61,220,151,0.16)" */
export function tint(hex: string, alpha: number): string {
  const n = parseInt(hex.slice(1), 16);
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${alpha})`;
}

export const MONO = 'ui-monospace, "SF Mono", "JetBrains Mono", Menlo, Consolas, monospace';
export const SANS = '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif';
export const TABULAR = { fontVariantNumeric: "tabular-nums", fontFeatureSettings: '"tnum" 1' } as const;
