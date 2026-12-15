import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { expect, it } from "vitest";
import { docFaults, removeAt, setAt, type Path, type SchemaReply } from "@/lib/config-schema";

const fixture = JSON.parse(
  readFileSync(resolve(process.cwd(), "tests/fixtures/config-fixture.json"), "utf8"),
) as { schema: SchemaReply; defaults: Record<string, unknown>; live: Record<string, unknown> };

// The shared fault table (spec §5.4): the browser must report the same (path, code) set as config.faults.
const shared = JSON.parse(
  readFileSync(resolve(process.cwd(), "../../config_faults.json"), "utf8"),
) as { cases: { name: string; base: "default" | "live"; patch: unknown[][]; faults: { path: Path; code: string }[]; web: boolean }[] };

const keyOf = (path: Path, code: string) => JSON.stringify([path, code]);

for (const c of shared.cases) {
  it(`fault table: ${c.name}`, () => {
    let doc: unknown = c.base === "live" ? fixture.live : fixture.defaults;
    for (const entry of c.patch) {
      doc = entry.length === 2 ? setAt(doc, entry[0] as Path, entry[1]) : removeAt(doc, entry[0] as Path);
    }
    const actual = docFaults(fixture.schema, doc).map((f) => keyOf(f.path, f.code)).sort();
    const expected = c.faults
      .filter((f) => c.web || f.code !== "format")
      .map((f) => keyOf(f.path, f.code))
      .sort();
    expect(actual).toEqual(expected);
  });
}
