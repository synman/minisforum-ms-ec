// Pure helpers of the Versions and defaults tab (spec §8.7). Times a person reads are US Eastern. Pure logic only.

const NY = "America/New_York";

function nyParts(date: Date): Record<string, string> {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: NY,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  }).formatToParts(date);
  return Object.fromEntries(parts.map((p) => [p.type, p.value]));
}

/** A saved version's time as `YYYY-MM-DD HH:mm:ss ET`. `ts` is seconds since the epoch, as the daemon's time.time(). */
export function versionWhen(ts: number): string {
  const p = nyParts(new Date(ts * 1000));
  return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}:${p.second} ET`;
}

/** The export file name for a moment: `boardctl-config-YYYYMMDD-HHmm.json`. */
export function exportName(now: Date): string {
  const p = nyParts(now);
  return `boardctl-config-${p.year}${p.month}${p.day}-${p.hour}${p.minute}.json`;
}

const NOT_OBJECT = "That file is not a JSON object. Nothing was loaded.";

/** An imported file's text as a config document, or the notice that refuses it. */
export function parseImport(text: string): { doc: Record<string, unknown> } | { error: string } {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return { error: NOT_OBJECT };
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return { error: NOT_OBJECT };
  return { doc: parsed as Record<string, unknown> };
}

/** The value with every object's keys in sorted order at every depth, so an export diffs cleanly. */
export function sortKeys(v: unknown): unknown {
  if (Array.isArray(v)) return v.map(sortKeys);
  if (typeof v === "object" && v !== null) {
    const out: Record<string, unknown> = {};
    for (const key of Object.keys(v).sort()) out[key] = sortKeys((v as Record<string, unknown>)[key]);
    return out;
  }
  return v;
}
