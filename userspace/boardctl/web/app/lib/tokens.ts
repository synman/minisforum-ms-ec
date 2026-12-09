/**
 * The only colour literals in the web app. Every token below is a CSS custom property
 * (`--bc-<key>`) emitted by MuiCssBaseline from one of the two schemes, so a theme flip
 * re-colours every static reference with no per-file edit. MUI palette entries need real
 * colours, so PALETTE reads the same table as hex.
 */
export const SCHEME = {
  dark: {
    cyan: "#4CC9F0", violet: "#9B8CFF", green: "#3DDC97", amber: "#FFB454", orange: "#FF8A5C",
    red: "#FF5C7A", blue: "#5AA9FF", pink: "#F78FB3", lilac: "#C2B8FF", slate: "#94A3B8",
    sun: "#FFE08A", idle: "#1E2A3D",
    "surface-base": "#0A0E14", "surface-rail": "#0C121C", "surface-paper": "#111722",
    "surface-raised": "#172030", "surface-track": "#1E2A3D",
    "text-primary": "#E6EDF7", "text-secondary": "#94A3B8", "text-disabled": "#5B6B82",
    divider: "rgba(148,163,184,0.16)", "on-accent": "#04121A", "app-edge": "#0E1522", "app-mid": "#111B2E",
    sheen: "rgba(255,255,255,0.035)", "glow-cyan": "rgba(76,201,240,0.10)",
    "glow-violet": "rgba(155,140,255,0.08)", "hover-row": "rgba(148,163,184,0.05)",
    "primary-light": "#8BE0F7", "primary-dark": "#1B9CC4", "secondary-light": "#C2B8FF",
    "secondary-dark": "#6C5CE7", "on-secondary": "#0B0820", "on-success": "#04160E",
    "on-warning": "#1A1002", "on-error": "#1A0308", "on-info": "#03101F",
    "action-hover": "rgba(148,163,184,0.08)", "action-selected": "rgba(76,201,240,0.14)",
  },
  light: {
    cyan: "#005F7D", violet: "#5338C6", green: "#07693F", amber: "#804B00", orange: "#A23A0E",
    red: "#B31B38", blue: "#1A55AD", pink: "#C23A78", lilac: "#6E60D4", slate: "#64748B",
    sun: "#8A6A00", idle: "#68788F",
    "surface-base": "#F0F3F8", "surface-rail": "#E7EDF4", "surface-paper": "#FFFFFF",
    "surface-raised": "#E9EEF5", "surface-track": "#D5DEE9",
    "text-primary": "#0F1A2B", "text-secondary": "#46566C", "text-disabled": "#586880",
    divider: "rgba(15,26,43,0.14)", "on-accent": "#FFFFFF", "app-edge": "#FFFFFF", "app-mid": "#F3F6FB",
    sheen: "rgba(15,26,43,0.02)", "glow-cyan": "rgba(0,95,125,0.06)",
    "glow-violet": "rgba(83,56,198,0.05)", "hover-row": "rgba(15,26,43,0.04)",
    "primary-light": "#2E8FB0", "primary-dark": "#004B63", "secondary-light": "#8A7CEB",
    "secondary-dark": "#3F27A8", "on-secondary": "#FFFFFF", "on-success": "#FFFFFF",
    "on-warning": "#FFFFFF", "on-error": "#FFFFFF", "on-info": "#FFFFFF",
    "action-hover": "rgba(15,26,43,0.05)", "action-selected": "rgba(0,95,125,0.10)",
  },
} as const;

export type Scheme = keyof typeof SCHEME;
type Token = keyof (typeof SCHEME)["dark"];

const v = (key: Token) => `var(--bc-${key})`;

export const COLOR = {
  cyan: v("cyan"), violet: v("violet"), green: v("green"), amber: v("amber"), orange: v("orange"),
  red: v("red"), blue: v("blue"), pink: v("pink"), lilac: v("lilac"), slate: v("slate"),
  sun: v("sun"), idle: v("idle"),
} as const;

export const SURFACE = {
  base: v("surface-base"), rail: v("surface-rail"), paper: v("surface-paper"),
  raised: v("surface-raised"), track: v("surface-track"),
} as const;

export const TEXT = { primary: v("text-primary"), secondary: v("text-secondary"), disabled: v("text-disabled") } as const;
export const DIVIDER = v("divider");

/** Single-use roles: text on a gradient fill, and the table row hover. */
export const CHROME = { onAccent: v("on-accent"), hoverRow: v("hover-row") } as const;

export type Stop = readonly [offsetPct: number, color: string];
export const GRADIENT = {
  power:   [[0, COLOR.cyan], [100, COLOR.violet]],
  heat:    [[0, COLOR.green], [55, COLOR.amber], [100, COLOR.red]],
  fan:     [[0, COLOR.blue], [100, COLOR.cyan]],
  battery: [[0, COLOR.red], [25, COLOR.amber], [60, COLOR.green], [100, COLOR.green]],
  solar:   [[0, COLOR.amber], [100, COLOR.sun]],
  warn:    [[0, COLOR.amber], [100, COLOR.orange]],
  danger:  [[0, COLOR.orange], [100, COLOR.red]],
  ok:      [[0, COLOR.green], [100, COLOR.cyan]],
  load:    [[0, COLOR.green], [60, COLOR.amber], [100, COLOR.red]],
} as const satisfies Record<string, readonly Stop[]>;
export type GradientName = keyof typeof GRADIENT;

/** "linear-gradient(90deg, var(--bc-cyan) 0%, var(--bc-violet) 100%)" */
export function cssGradient(name: GradientName, angleDeg = 90): string {
  return `linear-gradient(${angleDeg}deg, ${GRADIENT[name].map(([o, c]) => `${c} ${o}%`).join(", ")})`;
}

export const BACKDROP = {
  page: `radial-gradient(1200px 600px at 85% -10%, ${v("glow-cyan")}, transparent 60%), radial-gradient(900px 500px at -10% 110%, ${v("glow-violet")}, transparent 60%), ${v("surface-base")}`,
  card: `linear-gradient(180deg, ${v("sheen")} 0%, transparent 100%)`,
  appBar: `linear-gradient(90deg, ${v("app-edge")} 0%, ${v("app-mid")} 50%, ${v("app-edge")} 100%)`,
  navSelected: `linear-gradient(90deg, ${tint(COLOR.cyan, 0.18)} 0%, transparent 100%)`,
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

/** color-mix() of any colour (a var() reference or a literal) at a whole-percent alpha. */
export function tint(colour: string, alpha: number): string {
  return `color-mix(in srgb, ${colour} ${Math.round(alpha * 100)}%, transparent)`;
}

/** `--bc-*` declarations for one scheme, for MuiCssBaseline. */
export function schemeVars(scheme: Scheme): Record<string, string> {
  return Object.fromEntries(Object.entries(SCHEME[scheme]).map(([key, value]) => [`--bc-${key}`, value]));
}

const palette = (s: Scheme) => {
  const c = SCHEME[s];
  return {
    primary: { main: c.cyan, light: c["primary-light"], dark: c["primary-dark"], contrastText: c["on-accent"] },
    secondary: { main: c.violet, light: c["secondary-light"], dark: c["secondary-dark"], contrastText: c["on-secondary"] },
    success: { main: c.green, contrastText: c["on-success"] },
    warning: { main: c.amber, contrastText: c["on-warning"] },
    error: { main: c.red, contrastText: c["on-error"] },
    info: { main: c.blue, contrastText: c["on-info"] },
    background: { default: c["surface-base"], paper: c["surface-paper"] },
    text: { primary: c["text-primary"], secondary: c["text-secondary"], disabled: c["text-disabled"] },
    divider: c.divider,
    action: { hover: c["action-hover"], selected: c["action-selected"] },
  };
};
/** MUI palettes, one per scheme, built from SCHEME. */
export const PALETTE = { dark: palette("dark"), light: palette("light") } as const;

export const MONO = 'ui-monospace, "SF Mono", "JetBrains Mono", Menlo, Consolas, monospace';
export const SANS = '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif';
export const TABULAR = { fontVariantNumeric: "tabular-nums", fontFeatureSettings: '"tnum" 1' } as const;
