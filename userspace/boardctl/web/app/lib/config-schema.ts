// Schema nodes for the config page: a browser mirror of userspace/boardctl/schema.py and config.py faults().
// Pure logic only; the daemon's check op stays the authority (R11).

export type Seg = string | number;
export type Path = Seg[];
export type Fault = { path: Path; code: string; message: string };
export type SchemaNode = { type: string } & Record<string, unknown>;
export type SectionFile = { section: [string, string]; title: string; owner: string; default: unknown; schema: SchemaNode };
export type SchemaReply = {
  core: SchemaNode;
  plugin_entry: SchemaNode;
  sections: SectionFile[];
  skipped: Record<string, string>;
  fault_text: Record<string, string>;
  defaults: Record<string, unknown>;
};

const TYPE_WORDS: Record<string, string> = {
  number: "a number",
  integer: "a whole number",
  string: "text",
  boolean: "true or false",
  object: "an object",
  map: "an object",
  list: "a list",
};
const SECRET_WORDS = ["password", "token", "secret", "key"];

function isObj(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

/** The schema reply when every field is present and shaped as the daemon sends it, else null. */
export function schemaOf(body: unknown): SchemaReply | null {
  if (!isObj(body) || !isObj(body.core) || !isObj(body.plugin_entry) || !Array.isArray(body.sections)) return null;
  if (!isObj(body.skipped) || !isObj(body.fault_text) || !isObj(body.defaults)) return null;
  const sectionsOk = body.sections.every((s) => isObj(s) && Array.isArray(s.section) && isObj(s.schema));
  return sectionsOk ? (body as unknown as SchemaReply) : null;
}

/** The path segments joined with a space, U+203A and a space. */
export function pathText(path: Path): string {
  return path.map(String).join(" › ");
}

function fill(template: string, vars: Record<string, unknown>): string {
  return template.replace(/\{(\w+)\}/g, (whole, key: string) => (key in vars ? String(vars[key]) : whole));
}

function sameDocPath(a: Path, b: Path): boolean {
  return a.length === b.length && a.every((seg, i) => seg === b[i]);
}

export function deepEqual(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (Array.isArray(a) && Array.isArray(b)) return a.length === b.length && a.every((v, i) => deepEqual(v, b[i]));
  if (isObj(a) && isObj(b)) {
    const keys = Object.keys(a);
    return keys.length === Object.keys(b).length && keys.every((k) => k in b && deepEqual(a[k], b[k]));
  }
  return false;
}

function formatOk(name: string, value: string): boolean {
  if (name === "key") return value.includes("/");
  if (name === "abs_path") return value.startsWith("/");
  if (name === "lane_host") {
    if (value === "localhost") return true;
    const octets = value.split(".");
    if (octets.length !== 4 || !octets.every((o) => /^(0|[1-9]\d{0,2})$/.test(o) && Number(o) <= 255)) return false;
    return Number(octets[0]) === 127 || (Number(octets[0]) === 172 && Number(octets[1]) >= 16 && Number(octets[1]) <= 31);
  }
  return true; // regex_one_group is not checked in the browser (R11)
}

function typeOk(node: SchemaNode, value: unknown): boolean {
  switch (node.type) {
    case "number": return typeof value === "number";
    case "integer": return Number.isInteger(value);
    case "string": return typeof value === "string";
    case "boolean": return typeof value === "boolean";
    case "object":
    case "map": return isObj(value);
    case "list": return Array.isArray(value);
    default: return true;
  }
}

/** The faults of one value against one node (§2, minus regex_one_group). Every fault is collected. */
export function faultsOf(node: SchemaNode, value: unknown, path: Path, text: Record<string, string>): Fault[] {
  const fault = (at: Path, code: string, vars: Record<string, unknown> = {}): Fault => {
    const key = code === "format" ? `format:${String(node.format)}` : code;
    const body = fill(text[key] ?? "", { ...node, ...vars });
    return { path: [...at], code, message: at.length ? `${pathText(at)}: ${body}` : body };
  };
  if (node.null_ok === true && value === null) return [];
  if (node.type === "tuple") {
    const items = Array.isArray(node.items) ? node.items : [];
    if (!Array.isArray(value) || value.length !== items.length) {
      return [fault(path, "type", { type: `a list of ${items.length} items` })];
    }
  } else if (!typeOk(node, value)) {
    return [fault(path, "type", { type: TYPE_WORDS[node.type] ?? node.type })];
  }
  if (node.type === "any_of") {
    const options = Array.isArray(node.options) ? (node.options as SchemaNode[]) : [];
    return options.some((o) => faultsOf(o, value, path, text).length === 0) ? [] : [fault(path, "no_option")];
  }
  const out: Fault[] = [];
  out.push(...bounds(node, value, path, fault));
  const children = childFaults(node, value, path, text);
  out.push(...children);
  if (node.type === "object") out.push(...objectRules(node, value as Record<string, unknown>, path, children, fault));
  return out;
}

type FaultMaker = (at: Path, code: string, vars?: Record<string, unknown>) => Fault;

function bounds(node: SchemaNode, value: unknown, path: Path, fault: FaultMaker): Fault[] {
  const out: Fault[] = [];
  const kind = node.type;
  if (kind === "number" || kind === "integer") {
    const v = value as number;
    if ("min" in node && !(v >= (node.min as number))) out.push(fault(path, "min", { min: node.min }));
    if ("max" in node && !(v <= (node.max as number))) out.push(fault(path, "max", { max: node.max }));
    if ("xmin" in node && !(v > (node.xmin as number))) out.push(fault(path, "xmin", { xmin: node.xmin }));
    if (node.finite === true && !Number.isFinite(v)) out.push(fault(path, "finite"));
  } else if (kind === "string") {
    const s = value as string;
    if ("min_len" in node && s.length < (node.min_len as number)) out.push(fault(path, "min_len"));
    if ("pattern" in node && !matchesPattern(String(node.pattern), s)) out.push(fault(path, "pattern", { pattern: node.pattern }));
    if ("format" in node && !formatOk(String(node.format), s)) out.push(fault(path, "format"));
  } else if (kind === "object") {
    const obj = value as Record<string, unknown>;
    for (const name of (node.required as string[] | undefined) ?? []) {
      if (!(name in obj)) out.push(fault([...path, name], "required"));
    }
    if ((node.extra ?? "refuse") === "refuse") {
      const fields = (node.fields as Record<string, unknown> | undefined) ?? {};
      for (const name of Object.keys(obj)) if (!(name in fields)) out.push(fault([...path, name], "extra"));
    }
  } else if (kind === "list") {
    const list = value as unknown[];
    if ("min_items" in node && list.length < (node.min_items as number)) out.push(fault(path, "min_items", { min_items: node.min_items }));
    if ("max_items" in node && list.length > (node.max_items as number)) out.push(fault(path, "max_items", { max_items: node.max_items }));
    if ("unique_by" in node) out.push(...uniqueFaults(list, String(node.unique_by), path, fault));
    if ("rising_by" in node) out.push(...risingFaults(list, node.rising_by as number, path, fault));
  } else if (kind === "map" && "max_json_chars" in node) {
    if (daemonJsonLength(value) > (node.max_json_chars as number)) out.push(fault(path, "too_long", { max_json_chars: node.max_json_chars }));
  }
  return out;
}

/** The length config.py measures: json.dumps compact, which escapes every non-ASCII code unit as \\uXXXX. */
function daemonJsonLength(value: unknown): number {
  const compact = JSON.stringify(value) ?? "";
  return compact.replace(/[\u007f-\uffff]/g, (ch) => "\\u" + ch.charCodeAt(0).toString(16).padStart(4, "0")).length;
}

function matchesPattern(pattern: string, s: string): boolean {
  try {
    return new RegExp(`^(?:${pattern})$`).test(s);
  } catch {
    return false;
  }
}

function uniqueFaults(list: unknown[], field: string, path: Path, fault: FaultMaker): Fault[] {
  const out: Fault[] = [];
  const seen: unknown[] = [];
  list.forEach((item, index) => {
    if (!isObj(item) || !(field in item)) return;
    if (seen.some((s) => deepEqual(s, item[field]))) {
      out.push(fault([...path, index], "unique", { unique_by: field, value: item[field] }));
    } else {
      seen.push(item[field]);
    }
  });
  return out;
}

function risingFaults(list: unknown[], index: number, path: Path, fault: FaultMaker): Fault[] {
  const out: Fault[] = [];
  let prev: number | null = null;
  list.forEach((item, position) => {
    const cur = Array.isArray(item) && typeof item[index] === "number" ? item[index] : null;
    if (cur === null) return;
    if (prev !== null && !(cur > prev)) out.push(fault([...path, position], "rising"));
    prev = cur;
  });
  return out;
}

function childFaults(node: SchemaNode, value: unknown, path: Path, text: Record<string, string>): Fault[] {
  const out: Fault[] = [];
  if (node.type === "object") {
    const fields = (node.fields as Record<string, SchemaNode> | undefined) ?? {};
    const obj = value as Record<string, unknown>;
    for (const name of Object.keys(obj)) if (name in fields) out.push(...faultsOf(fields[name], obj[name], [...path, name], text));
  } else if (node.type === "map") {
    const map = value as Record<string, unknown>;
    for (const [name, item] of Object.entries(map)) {
      if (isObj(node.keys)) out.push(...faultsOf(node.keys as SchemaNode, name, [...path, name], text));
      if (isObj(node.values)) out.push(...faultsOf(node.values as SchemaNode, item, [...path, name], text));
    }
  } else if (node.type === "list" && isObj(node.items)) {
    (value as unknown[]).forEach((item, index) => out.push(...faultsOf(node.items as SchemaNode, item, [...path, index], text)));
  } else if (node.type === "tuple") {
    const items = (node.items as SchemaNode[]) ?? [];
    (value as unknown[]).forEach((item, index) => out.push(...faultsOf(items[index], item, [...path, index], text)));
  }
  return out;
}

function objectRules(node: SchemaNode, value: Record<string, unknown>, path: Path, children: Fault[], fault: FaultMaker): Fault[] {
  const out: Fault[] = [];
  const failed = new Set(children.filter((f) => f.path.length > path.length).map((f) => f.path[path.length]));
  for (const rule of (node.rules as Record<string, unknown>[] | undefined) ?? []) {
    if (rule.rule === "le") {
      const a = String(rule.a);
      const b = String(rule.b);
      if (!(a in value) || !(b in value) || failed.has(a) || failed.has(b)) continue;
      const va = value[a];
      const vb = value[b];
      if (typeof va === typeof vb && (typeof va === "number" || typeof va === "string") && va > (vb as typeof va)) {
        out.push(fault([...path, a], "le", { b: vb }));
      }
    } else if (rule.rule === "key_of") {
      const field = String(rule.field);
      const mapName = String(rule.map);
      const mp = value[mapName];
      if (field in value && typeof value[field] === "string" && isObj(mp) && !Object.keys(mp).includes(value[field] as string)) {
        out.push(fault([...path, field], "key_of", { map: Object.keys(mp).sort().join(", ") }));
      }
    }
  }
  return out;
}

/** The faults of a whole document, in the order of config.faults (§5.1). Never throws. */
export function docFaults(schema: SchemaReply, doc: unknown): Fault[] {
  if (!isObj(doc)) return [{ path: [], code: "not_object", message: textOf(schema, "not_object") }];
  const known = Object.keys(schema.defaults);
  const out: Fault[] = [];
  for (const key of Object.keys(doc).filter((k) => !known.includes(k)).sort()) {
    out.push({ path: [key], code: "unknown_key", message: `${key}: ${textOf(schema, "unknown_key")}` });
  }
  for (const path of secretPaths(doc)) {
    out.push({ path, code: "secret_name", message: `${pathText(path)}: ${textOf(schema, "secret_name")}` });
  }
  const coreValue: Record<string, unknown> = { ...schema.defaults };
  for (const key of Object.keys(doc)) if (known.includes(key)) coreValue[key] = doc[key];
  out.push(...faultsOf(schema.core, coreValue, [], schema.fault_text).filter((f) => f.code !== "extra"));
  for (const seg0 of ["clients", "plugins"]) {
    const entries = isObj(doc[seg0]) ? (doc[seg0] as Record<string, unknown>) : {};
    for (const [seg1, value] of Object.entries(entries)) {
      if (!isObj(value)) continue;
      const node = sectionNode(schema, seg0, seg1);
      if (node === null) continue;
      out.push(...faultsOf(node, value, [seg0, seg1], schema.fault_text));
    }
  }
  return out;
}

function textOf(schema: SchemaReply, code: string): string {
  return schema.fault_text[code] ?? "";
}

function secretPaths(node: unknown, prefix: string[] = []): Path[] {
  const found: Path[] = [];
  if (!isObj(node)) return found;
  for (const [name, value] of Object.entries(node)) {
    const path = [...prefix, name];
    const words = name.toLowerCase().split(/[^a-z0-9]+/);
    if (SECRET_WORDS.some((w) => words.includes(w))) found.push(path);
    found.push(...secretPaths(value, path));
  }
  return found;
}

/** The node that checks one section's value: the section file's schema, the merged plugin node, or null when unchecked. */
function sectionNode(schema: SchemaReply, seg0: string, seg1: string): SchemaNode | null {
  const own = schema.sections.find((s) => s.section[0] === seg0 && s.section[1] === seg1)?.schema;
  if (seg0 === "clients") return own ?? null;
  const entry = schema.plugin_entry;
  if (own === undefined) return entry as SchemaNode;
  const ownFields = (own.fields as Record<string, unknown> | undefined) ?? {};
  const enabled = ((entry.fields as Record<string, unknown>).enabled) ?? {};
  const merged: SchemaNode = { type: "object", fields: { ...ownFields, enabled } };
  for (const k of ["required", "extra", "rules"]) if (k in own) merged[k] = own[k];
  return merged;
}

/** The node at a path, or null. A section with no schema file resolves to {type: "json"}. */
export function nodeAt(schema: SchemaReply, path: Path): SchemaNode | null {
  if (path.length === 0) return null;
  const [head, ...rest] = path;
  let node: SchemaNode | null = null;
  if ((head === "clients" || head === "plugins") && path.length >= 2) {
    node = sectionNode(schema, String(head), String(path[1])) ?? { type: "json" };
    return descend(node, path.slice(2));
  }
  const fields = (schema.core.fields as Record<string, SchemaNode> | undefined) ?? {};
  node = fields[String(head)] ?? null;
  return node === null ? null : descend(node, rest);
}

function descend(start: SchemaNode | null, rest: Path): SchemaNode | null {
  let node = start;
  for (const seg of rest) {
    if (node === null) return null;
    node = child(node, seg);
  }
  return node;
}

function child(node: SchemaNode, seg: Seg): SchemaNode | null {
  if (node.type === "object") {
    const fields = (node.fields as Record<string, SchemaNode> | undefined) ?? {};
    return fields[String(seg)] ?? null;
  }
  if (node.type === "map") return isObj(node.values) ? (node.values as SchemaNode) : null;
  if (node.type === "list") return isObj(node.items) ? (node.items as SchemaNode) : null;
  if (node.type === "tuple") return (node.items as SchemaNode[])[Number(seg)] ?? null;
  if (node.type === "any_of") {
    for (const option of (node.options as SchemaNode[]) ?? []) {
      const found = child(option, seg);
      if (found !== null) return found;
    }
  }
  return null;
}

/** Each segment's node label, else the segment itself, joined with " › ". */
export function labelAt(schema: SchemaReply, path: Path): string {
  const labels: string[] = [];
  path.forEach((seg, i) => {
    const node = nodeAt(schema, path.slice(0, i + 1));
    labels.push(node && typeof node.label === "string" ? node.label : String(seg));
  });
  return labels.join(" › ");
}

export function getAt(doc: unknown, path: Path): unknown {
  let cur: unknown = doc;
  for (const seg of path) {
    if (cur === null || typeof cur !== "object") return undefined;
    cur = (cur as Record<string | number, unknown>)[seg];
  }
  return cur;
}

/** A copy of doc with the value set at path. Missing parents become {}. */
export function setAt(doc: unknown, path: Path, value: unknown): unknown {
  if (path.length === 0) return value;
  const [head, ...rest] = path;
  const base = doc !== null && typeof doc === "object" ? (doc as Record<string | number, unknown>) : {};
  const copy: Record<string | number, unknown> = Array.isArray(base) ? [...base] as unknown as Record<number, unknown> : { ...base };
  copy[head] = setAt(base[head], rest, value);
  return copy;
}

/** A copy of doc with the key at path dropped. */
export function removeAt(doc: unknown, path: Path): unknown {
  if (path.length === 0 || doc === null || typeof doc !== "object") return doc;
  const [head, ...rest] = path;
  const base = doc as Record<string | number, unknown>;
  if (!(head in base)) return doc;
  if (rest.length === 0) {
    if (Array.isArray(base)) return base.filter((_, i) => i !== Number(head));
    const copy = { ...base };
    delete copy[head];
    return copy;
  }
  return setAt(doc, [head], removeAt(base[head], rest));
}

/** The value the default document holds at path, else the node's own default, else none. */
export function defaultAt(schema: SchemaReply, defaultsDoc: unknown, path: Path): { has: boolean; value: unknown } {
  const fromDoc = getAt(defaultsDoc, path);
  if (fromDoc !== undefined) return { has: true, value: fromDoc };
  const node = nodeAt(schema, path);
  if (node !== null && "default" in node) return { has: true, value: node.default };
  return { has: false, value: undefined };
}

/** §5.3: an absent field is at default when no default exists or the node declares one; a present field when it deep-equals the default. */
export function atDefault(schema: SchemaReply, defaultsDoc: unknown, doc: unknown, path: Path): boolean {
  const value = getAt(doc, path);
  const d = defaultAt(schema, defaultsDoc, path);
  const node = nodeAt(schema, path);
  const declares = node !== null && "default" in node;
  if (value === undefined) return !d.has || declares;
  return d.has && deepEqual(value, d.value);
}

export function rangeText(node: SchemaNode): string {
  const has = (k: string) => k in node;
  let text = "";
  if (has("min") && has("max")) text = `${node.min} to ${node.max}`;
  else if (has("min")) text = `at least ${node.min}`;
  else if (has("max")) text = `at most ${node.max}`;
  else if (has("xmin")) text = `more than ${node.xmin}`;
  if (text !== "" && typeof node.unit === "string") text += ` ${node.unit}`;
  return text;
}

/** Every core key except plugins and clients as [key], then every field of every section as [seg0, seg1, field]. */
export function leafPaths(schema: SchemaReply): Path[] {
  const core = Object.keys(schema.core.fields as Record<string, unknown>)
    .filter((k) => k !== "plugins" && k !== "clients")
    .map((k) => [k]);
  const sections = schema.sections.flatMap((s) =>
    Object.keys((s.schema.fields as Record<string, unknown> | undefined) ?? {}).map((f) => [s.section[0], s.section[1], f]),
  );
  return [...core, ...sections];
}
