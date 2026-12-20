import { DASH } from "@/lib/board-model";

const INT = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });

const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const ints = (n: number): string => INT.format(Math.round(n));

export function fmtInt(v: unknown): string {
  const n = num(v);
  return n === null ? DASH : ints(n);
}

export function fmtW(v: unknown): string {
  const n = num(v);
  return n === null ? DASH : `${ints(n)} W`;
}

export function fmtC(v: unknown): string {
  const n = num(v);
  return n === null ? DASH : `${ints(n)} °C`;
}

export function fmtPct(v: unknown): string {
  const n = num(v);
  return n === null ? DASH : `${ints(n)}%`;
}

export function fmtRpm(v: unknown): string {
  const n = num(v);
  return n === null ? DASH : `${ints(n)} rpm`;
}

export function fmtMhz(v: unknown): string {
  const n = num(v);
  return n === null ? DASH : `${ints(n)} MHz`;
}

/** "+180 MHz", "−200 MHz" (U+2212), "0 MHz". */
export function fmtSigned(v: unknown, unit: string): string {
  const n = num(v);
  if (n === null) return DASH;
  const r = Math.round(n);
  if (r === 0) return `0${unit}`;
  return r > 0 ? `+${ints(r)}${unit}` : `−${ints(-r)}${unit}`;
}

/** "98 h 59 min", "45 min". Negative or missing is DASH. */
export function fmtDuration(min: unknown): string {
  const n = num(min);
  if (n === null || n < 0) return DASH;
  const r = Math.round(n);
  const h = Math.floor(r / 60);
  const m = r % 60;
  return h > 0 ? `${ints(h)} h ${m} min` : `${m} min`;
}

/** "21.6 of 23.9 GiB" from two GiB values, one decimal; DASH when either is missing. */
export function fmtGib(used: unknown, total: unknown): string {
  const u = num(used);
  const t = num(total);
  return u === null || t === null ? DASH : `${u.toFixed(1)} of ${t.toFixed(1)} GiB`;
}

/** "9 W of 110 W"; a missing side prints DASH in its place. */
export function fmtRatio(v: unknown, max: unknown, unit: string): string {
  const side = (x: unknown) => {
    const n = num(x);
    return n === null ? DASH : `${ints(n)}${unit}`;
  };
  return `${side(v)} of ${side(max)}`;
}
