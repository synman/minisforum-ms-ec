export type JournalKind = "set" | "clear" | "write" | "plugin" | "trip" | "other";

const KINDS: ReadonlySet<string> = new Set(["set", "clear", "write", "plugin", "trip"]);

/** The kind of a journal entry by its event name. Any other event, such as boot, is "other". */
export function journalKind(entry: Record<string, unknown>): JournalKind {
  const event = entry.event;
  return typeof event === "string" && KINDS.has(event) ? (event as JournalKind) : "other";
}

/** A write that set a value to the value it already had. */
export function isNoopWrite(entry: Record<string, unknown>): boolean {
  return entry.event === "write" && JSON.stringify(entry.old) === JSON.stringify(entry.new);
}

/** Entries per minute for the last `minutes` minutes, oldest first. Entries without a numeric ts are skipped. */
export function perMinute(entries: Record<string, unknown>[], nowS: number, minutes: number): number[] {
  const counts = new Array<number>(minutes).fill(0);
  for (const e of entries) {
    const ts = e.ts;
    if (typeof ts !== "number") continue;
    for (let i = 0; i < minutes; i++) {
      if (nowS - (minutes - i) * 60 <= ts && ts < nowS - (minutes - i - 1) * 60) {
        counts[i] += 1;
        break;
      }
    }
  }
  return counts;
}
