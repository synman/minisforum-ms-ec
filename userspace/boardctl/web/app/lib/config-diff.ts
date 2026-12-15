// The review dialog's rows and warnings for a pending config change (spec §8.5). Pure logic only.
import { diffEdits } from "@/lib/config-draft";
import { deepEqual, getAt, labelAt, pathText, type Path, type SchemaReply } from "@/lib/config-schema";

export type ChangeRow = { path: Path; label: string; kind: "changed" | "added" | "removed"; before: string; after: string };

const SHOW_MAX = 80;

/** A value as the review table shows it: a missing value is a dash, a structure is compact JSON cut at 80 characters. */
export function showValue(v: unknown): string {
  if (v === undefined) return "—";
  if (typeof v === "string") return v;
  if (typeof v === "object" && v !== null) {
    const json = JSON.stringify(v);
    return json.length > SHOW_MAX ? `${json.slice(0, SHOW_MAX)}…` : json;
  }
  return String(v);
}

/** One row per changed leaf, found the way the draft's diffEdits finds them, sorted by path text. */
export function changeRows(schema: SchemaReply, before: unknown, after: unknown): ChangeRow[] {
  return diffEdits(before, after)
    .map((edit): ChangeRow => {
      const label = labelAt(schema, edit.path);
      const now = getAt(before, edit.path);
      if (edit.op === "remove") return { path: edit.path, label, kind: "removed", before: showValue(now), after: "removed" };
      return {
        path: edit.path,
        label,
        kind: now === undefined ? "added" : "changed",
        before: showValue(now),
        after: showValue(edit.value),
      };
    })
    .sort((a, b) => {
      const x = pathText(a.path);
      const y = pathText(b.path);
      return x < y ? -1 : x > y ? 1 : 0;
    });
}

const keysOf = (v: unknown): string[] => (typeof v === "object" && v !== null && !Array.isArray(v) ? Object.keys(v) : []);
const listOf = (v: unknown): unknown[] => (Array.isArray(v) ? v : []);

/**
 * The warnings a change raises, in the spec's order, each only when it applies. `defaultsDoc` is the system default
 * document (the config_defaults reply); the schema alone does not hold the clients sections it compares against.
 */
export function changeWarnings(schema: SchemaReply, before: unknown, after: unknown, defaultsDoc: unknown): string[] {
  const b = (path: Path) => getAt(before, path);
  const a = (path: Path) => getAt(after, path);
  const warnings: string[] = [];

  const released = listOf(b(["manage"])).filter((key) => !listOf(a(["manage"])).includes(key));
  if (released.length > 0) warnings.push(`Released to its BIOS, firmware or driver: ${released.join(", ")}.`);

  const tripsRemoved = keysOf(b(["trips"])).filter((key) => !keysOf(a(["trips"])).includes(key));
  if (tripsRemoved.length > 0) warnings.push(`Over-temperature trip removed for: ${tripsRemoved.join(", ")}.`);

  if (!deepEqual(b(["plugins_dir"]), a(["plugins_dir"]))) {
    warnings.push("Changing the plugins folder releases every managed key and reloads every plugin.");
  }
  if (!deepEqual(b(["socket"]), a(["socket"]))) {
    warnings.push("The socket path applies when the daemon next starts. Every client must then use the new path.");
  }
  if (!deepEqual(b(["write_group"]), a(["write_group"]))) {
    warnings.push("The write group's hold on the socket file applies when the daemon next starts.");
  }

  for (const name of keysOf(b(["clients"]))) {
    if (a(["clients", name]) !== undefined) continue;
    const title = schema.sections.find((s) => s.section[0] === "clients" && s.section[1] === name)?.title ?? name;
    warnings.push(`${title} settings are removed, so it stops.`);
  }

  if (deepEqual(after, defaultsDoc)) {
    warnings.push("This is the system default. boardctl will manage nothing: every fan, limit and clock returns to its BIOS, firmware or driver. Alerts, drift checks and the over-temperature trip stop.");
  }
  return warnings;
}
