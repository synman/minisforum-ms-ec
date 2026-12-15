import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import {
  atDefault, docFaults, faultsOf, getAt, leafPaths, nodeAt, pathText, rangeText, removeAt, schemaOf, setAt,
  type Path, type SchemaNode, type SchemaReply,
} from "@/lib/config-schema";

const fixture = JSON.parse(
  readFileSync(resolve(process.cwd(), "tests/fixtures/config-fixture.json"), "utf8"),
) as { schema: SchemaReply; defaults: Record<string, unknown>; live: Record<string, unknown> };
const schema = fixture.schema;
const text = schema.fault_text;

const shared = JSON.parse(
  readFileSync(resolve(process.cwd(), "../../config_faults.json"), "utf8"),
) as { cases: { name: string; base: string; patch: [Path, ...unknown[]][]; faults: { path: Path; code: string }[]; web: boolean }[] };

const CURVE: SchemaNode = {
  type: "object", required: ["input", "points"], extra: "refuse",
  fields: {
    input: { type: "string", format: "key" },
    points: {
      type: "list", min_items: 2, max_items: 16, rising_by: 0,
      items: { type: "tuple", items: [{ type: "number", finite: true }, { type: "integer" }] },
    },
    hysteresis: { type: "number", min: 0, finite: true },
    hold_s: { type: "number", min: 0, max: 3600 },
  },
};

type Row = { name: string; node: SchemaNode; value: unknown; expect: [Path, string][] };

// One row per fault code and per cross-field rule of §2.2 and §2.4; each asserts the exact (path, code) list.
const ROWS: Row[] = [
  { name: "type number", node: { type: "number" }, value: "1", expect: [[[], "type"]] },
  { name: "type integer", node: { type: "integer" }, value: 1.5, expect: [[[], "type"]] },
  { name: "type tuple length", node: { type: "tuple", items: [{ type: "number" }, { type: "number" }] }, value: [1], expect: [[[], "type"]] },
  { name: "null_ok passes null", node: { type: "number", null_ok: true }, value: null, expect: [] },
  { name: "min", node: { type: "number", min: 1 }, value: 0, expect: [[[], "min"]] },
  { name: "max", node: { type: "number", max: 1 }, value: 2, expect: [[[], "max"]] },
  { name: "xmin", node: { type: "number", xmin: 0 }, value: 0, expect: [[[], "xmin"]] },
  { name: "finite", node: { type: "number", finite: true }, value: Number.POSITIVE_INFINITY, expect: [[[], "finite"]] },
  { name: "min_len", node: { type: "string", min_len: 1 }, value: "", expect: [[[], "min_len"]] },
  { name: "pattern", node: { type: "string", pattern: "a+" }, value: "b", expect: [[[], "pattern"]] },
  { name: "format key", node: { type: "string", format: "key" }, value: "x", expect: [[[], "format"]] },
  { name: "format abs_path", node: { type: "string", format: "abs_path" }, value: "rel", expect: [[[], "format"]] },
  { name: "lane_host localhost", node: { type: "string", format: "lane_host" }, value: "localhost", expect: [] },
  { name: "lane_host 127 accepted", node: { type: "string", format: "lane_host" }, value: "127.0.0.1", expect: [] },
  { name: "lane_host 172.16 accepted", node: { type: "string", format: "lane_host" }, value: "172.16.0.1", expect: [] },
  { name: "lane_host 172.31 accepted", node: { type: "string", format: "lane_host" }, value: "172.31.255.9", expect: [] },
  { name: "lane_host 172.15 refused", node: { type: "string", format: "lane_host" }, value: "172.15.0.1", expect: [[[], "format"]] },
  { name: "lane_host 172.32 refused", node: { type: "string", format: "lane_host" }, value: "172.32.0.1", expect: [[[], "format"]] },
  { name: "lane_host LAN refused", node: { type: "string", format: "lane_host" }, value: "10.0.0.5", expect: [[[], "format"]] },
  { name: "required", node: { type: "object", required: ["a"], fields: { a: { type: "number" } } }, value: {}, expect: [[["a"], "required"]] },
  { name: "extra refuse", node: { type: "object", fields: { a: { type: "number" } } }, value: { a: 1, b: 2 }, expect: [[["b"], "extra"]] },
  { name: "min_items", node: { type: "list", min_items: 2 }, value: [1], expect: [[[], "min_items"]] },
  { name: "max_items", node: { type: "list", max_items: 1 }, value: [1, 2], expect: [[[], "max_items"]] },
  {
    name: "unique_by", node: { type: "list", unique_by: "name", items: { type: "object", fields: { name: { type: "string" } } } },
    value: [{ name: "a" }, { name: "a" }], expect: [[[1], "unique"]],
  },
  {
    name: "rising_by", node: { type: "list", rising_by: 0, items: { type: "tuple", items: [{ type: "number" }] } },
    value: [[2], [1]], expect: [[[1], "rising"]],
  },
  { name: "too_long over the limit", node: { type: "map", max_json_chars: 13 }, value: { k: "é" }, expect: [[[], "too_long"]] },
  { name: "too_long at the limit", node: { type: "map", max_json_chars: 14 }, value: { k: "é" }, expect: [] },
  {
    name: "le", node: { type: "object", fields: { a: { type: "number" }, b: { type: "number" } }, rules: [{ rule: "le", a: "a", b: "b" }] },
    value: { a: 3, b: 2 }, expect: [[["a"], "le"]],
  },
  {
    name: "le skipped when a already failed",
    node: {
      type: "object",
      fields: { a: { type: "number", max: 5 }, b: { type: "number" } },
      rules: [{ rule: "le", a: "a", b: "b" }],
    },
    value: { a: 9, b: 3 }, expect: [[["a"], "max"]],
  },
  {
    name: "key_of", node: { type: "object", fields: { f: { type: "string" }, m: { type: "object", extra: "keep" } }, rules: [{ rule: "key_of", field: "f", map: "m" }] },
    value: { f: "z", m: { a: 1 } }, expect: [[["f"], "key_of"]],
  },
  { name: "no_option", node: { type: "any_of", options: [{ type: "number" }, { type: "string" }] }, value: true, expect: [[[], "no_option"]] },
  { name: "any_of passes on one option", node: { type: "any_of", options: [{ type: "number" }, { type: "string" }] }, value: 1, expect: [] },
  { name: "child path", node: { type: "map", values: { type: "number", min: 0 } }, value: { k: -1 }, expect: [[["k"], "min"]] },
];

const pairs = (faults: { path: Path; code: string }[]) => faults.map((f) => [f.path, f.code]);

describe("config-schema", () => {
  it.each(ROWS)("faultsOf: $name", ({ node, value, expect: want }) => {
    expect(pairs(faultsOf(node, value, [], text))).toEqual(want);
  });

  it("schemaOf accepts the fixture and refuses a reply missing core", () => {
    expect(schemaOf(fixture.schema)).not.toBeNull();
    const { core: _core, ...withoutCore } = fixture.schema;
    expect(schemaOf(withoutCore)).toBeNull();
  });

  it("pathText joins with ›", () => {
    expect(pathText(["clients", "policy", 0, "input"])).toBe("clients › policy › 0 › input");
  });

  it("faultsOf matches the worked examples", () => {
    const base = { input: "ec/temp_cpu", points: [[45, 77], [60, 128]] };
    const cases: [unknown, [Path, string][]][] = [
      [base, []],
      [{ ...base, input: "temp" }, [[["input"], "format"]]],
      [{ ...base, points: [[45, 77]] }, [[["points"], "min_items"]]],
      [{ ...base, points: [[60, 77], [45, 128]] }, [[["points", 1], "rising"]]],
      [{ ...base, points: [[45, 77.5], [60, 128]] }, [[["points", 0, 1], "type"]]],
      [{ ...base, note: 1 }, [[["note"], "extra"]]],
      [{ points: base.points }, [[["input"], "required"]]],
    ];
    for (const [value, expected] of cases) expect(pairs(faultsOf(CURVE, value, [], text))).toEqual(expected);
  });

  it("faultsOf skips regex_one_group", () => {
    expect(faultsOf({ type: "string", format: "regex_one_group" }, "(a)(b)", [], text)).toEqual([]);
  });

  it("the shared fault table matches", () => {
    for (const c of shared.cases.filter((x) => x.web)) {
      let doc: unknown = structuredClone(c.base === "default" ? fixture.defaults : fixture.live);
      for (const [p, ...value] of c.patch) doc = value.length ? setAt(doc, p, value[0]) : removeAt(doc, p);
      const got = new Set(docFaults(schema, doc).map((f) => `${JSON.stringify(f.path)}|${f.code}`));
      const want = new Set(c.faults.map((f) => `${JSON.stringify(f.path)}|${f.code}`));
      expect({
        extra: [...got].filter((x) => !want.has(x)),
        missing: [...want].filter((x) => !got.has(x)),
      }, c.name).toEqual({ extra: [], missing: [] });
    }
  });

  it("docFaults is clean for the default and live fixtures", () => {
    expect(docFaults(schema, fixture.defaults)).toEqual([]);
    expect(docFaults(schema, fixture.live)).toEqual([]);
  });

  it("docFaults names a non-object document", () => {
    expect(pairs(docFaults(schema, []))).toEqual([[[], "not_object"]]);
  });

  it("docFaults reports unknown_key and secret_name", () => {
    expect(pairs(docFaults(schema, { colour: 1 }))).toEqual([[["colour"], "unknown_key"]]);
    expect(pairs(docFaults(schema, { clients: { ui: { api_token: "x" } } }))).toEqual([
      [["clients", "ui", "api_token"], "secret_name"],
      [["clients", "ui", "api_token"], "extra"],
    ]);
  });

  it("docFaults drops extra faults on the core", () => {
    const split = { "nvml-gpu/ada_power_limit_w": 80, "nvml-gpu/blackwell_power_limit_w": 90, foo: 1 };
    expect(docFaults(schema, { split_w: split })).toEqual([]);
  });

  it("docFaults checks a section entry only once, through the core", () => {
    expect(pairs(docFaults(schema, { clients: { ui: 5 } }))).toEqual([[["clients", "ui"], "type"]]);
  });

  it("docFaults checks the merged plugin node's enabled switch", () => {
    expect(pairs(docFaults(schema, { plugins: { lanes: { enabled: "yes", lanes: {} } } }))).toEqual([
      [["plugins", "lanes", "enabled"], "type"],
    ]);
    expect(pairs(docFaults(schema, { plugins: { ec: { enabled: "yes" } } }))).toEqual([
      [["plugins", "ec", "enabled"], "type"],
    ]);
  });

  it("setAt creates parents and copies", () => {
    const input = { a: 1 };
    const out = setAt(input, ["b", "c"], 2) as Record<string, unknown>;
    expect(out).toEqual({ a: 1, b: { c: 2 } });
    expect(input).toEqual({ a: 1 });
  });

  it("removeAt drops the key", () => {
    expect(removeAt({ a: 1, b: 2 }, ["a"])).toEqual({ b: 2 });
  });

  it("nodeAt resolves a plugin entry, a section field and an unknown section", () => {
    const entry = nodeAt(schema, ["plugins", "ec"]);
    expect(entry?.type).toBe("object");
    expect(Object.keys(entry?.fields as object)).toContain("enabled");
    expect(nodeAt(schema, ["clients", "ui", "fan_rpm"])?.type).toBe("map");
    expect(nodeAt(schema, ["clients", "mystery"])).toEqual({ type: "json" });
  });

  it("atDefault follows §5.3", () => {
    const defaults = fixture.defaults;
    expect(atDefault(schema, defaults, {}, ["tick_s"])).toBe(true);
    expect(atDefault(schema, defaults, { tick_s: 1.0 }, ["tick_s"])).toBe(true);
    expect(atDefault(schema, defaults, { tick_s: 2 }, ["tick_s"])).toBe(false);
    expect(getAt(fixture.live, ["tick_s"])).toBe(5);
  });

  it("atDefault is true for an absent field with no default anywhere", () => {
    expect(nodeAt(schema, ["plugins", "ec", "enabled"])?.default).toBeUndefined();
    expect(atDefault(schema, fixture.defaults, {}, ["plugins", "ec", "enabled"])).toBe(true);
  });

  it("rangeText rows", () => {
    expect(rangeText({ type: "number", min: 0.5, max: 60, unit: "s" })).toBe("0.5 to 60 s");
    expect(rangeText({ type: "number", min: 1 })).toBe("at least 1");
    expect(rangeText({ type: "number", max: 5 })).toBe("at most 5");
    expect(rangeText({ type: "number", xmin: 0 })).toBe("more than 0");
  });

  it("leafPaths lists the 22 core keys other than plugins and clients, and every section field", () => {
    const leaves = leafPaths(schema);
    const core = leaves.filter((p) => p.length === 1);
    expect(core).toHaveLength(22);
    expect(core).not.toContainEqual(["plugins"]);
    expect(core).not.toContainEqual(["clients"]);
    expect(leaves).toContainEqual(["clients", "ui", "fan_rpm"]);
  });
});
