// Board control rows and the start-bound line of the two restart keys (spec §8.7). Pure logic, no React.
import { asObject, DASH, finiteNumber } from "@/lib/board-model";
import { inGroup, isManaged } from "@/lib/pages-model";

export type ManagedRow = {
  key: string; managed: boolean; target: number | null; override: number | null;
  now: string; range: string; budget: boolean;
};

/** The table rows of the Managed keys panel: the union of `manage`, the keys of `targets` and of `overrides`, sorted by key. */
export function managedRows(doc: unknown, list: unknown): ManagedRow[] {
  const d = asObject(doc);
  const manage = Array.isArray(d.manage) ? d.manage.map(String) : [];
  const targets = asObject(d.targets);
  const overrides = asObject(d.overrides);
  const actuators = asObject(asObject(list).actuators);
  const keys = [...new Set([...manage, ...Object.keys(targets), ...Object.keys(overrides)])].sort();
  return keys.map((key) => {
    const entry = asObject(actuators[key]);
    const min = finiteNumber(entry.min);
    const max = finiteNumber(entry.max);
    const value = entry.value;
    const unit = typeof entry.unit === "string" && entry.unit !== "" ? ` ${entry.unit}` : "";
    return {
      key,
      managed: isManaged(d, key),
      target: finiteNumber(targets[key]),
      override: finiteNumber(overrides[key]),
      now: typeof value === "number" || typeof value === "string" ? String(value) : DASH,
      range: min === null || max === null ? DASH : `${min}–${max}${unit}`,
      budget: inGroup(key),
    };
  });
}

/** The start-bound chip and text of `socket` or `write_group` (SB1 to SB5, first matching row wins). */
export function startBound(
  key: "socket" | "write_group",
  base: unknown,
  doc: unknown,
  status: unknown,
  defaults: Record<string, unknown>,
): { chip: string | null; text: string | null } {
  const saved = Object.prototype.hasOwnProperty.call(asObject(base), key) ? asObject(base)[key] : defaults[key];
  const draft = Object.prototype.hasOwnProperty.call(asObject(doc), key) ? asObject(doc)[key] : defaults[key];
  const serving = asObject(asObject(status).serving)[key];
  if (typeof serving !== "string") {
    return { chip: "applies at restart", text: "The daemon does not report the value it is using." };
  }
  if (draft !== saved) return { chip: "applies at restart", text: "Takes effect when the daemon next starts." };
  if (saved !== serving) {
    const tail = key === "socket" ? " Every client must then use the new path." : "";
    return { chip: "pending restart", text: `Saved: ${String(saved)}. In use until the daemon restarts: ${serving}.${tail}` };
  }
  return { chip: null, text: null };
}
