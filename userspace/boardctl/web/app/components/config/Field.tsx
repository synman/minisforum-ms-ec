"use client";

import { useEffect, useState } from "react";
import {
  Autocomplete, Box, Button, Checkbox, Chip, FormControlLabel, InputAdornment, MenuItem, Stack, Switch,
  Table, TableBody, TableCell, TableRow, TextField, Typography,
} from "@mui/material";
import {
  atDefault, defaultAt, faultsOf, getAt, nodeAt, rangeText, removeAt, setAt,
  type Fault, type Path, type SchemaNode, type SchemaReply, type Seg,
} from "@/lib/config-schema";

export type FieldHost = {
  schema: SchemaReply | null;
  defaultsDoc: unknown;
  doc: unknown;
  faults: Fault[];
  suggestions: { actuators: string[]; readings: string[]; plugins: string[] };
  set(path: Path, value: unknown): void;
  remove(path: Path): void;
  reset(path: Path): void;
};

type Props = { host: FieldHost; path: Path; node?: SchemaNode; label?: string };
type ControlProps = { host: FieldHost; path: Path; node: SchemaNode; label: string; shown: unknown; value: unknown };

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const hasOwn = (o: object, k: string) => Object.prototype.hasOwnProperty.call(o, k);
const sameDocPath = (a: Path, b: Path) => a.length === b.length && a.every((seg, i) => seg === b[i]);
const pretty = (v: unknown) => (v === undefined ? "" : JSON.stringify(v, null, 2));

/** A required field, or any tuple element and list item of a whole value: empty text there is not removed. */
function isRequired(host: FieldHost, path: Path): boolean {
  if (host.schema === null || path.length === 0) return false;
  const parent = nodeAt(host.schema, path.slice(0, -1));
  if (parent === null) return false;
  if (parent.type === "tuple") return true;
  const required = Array.isArray(parent.required) ? (parent.required as Seg[]) : [];
  return required.includes(path[path.length - 1]);
}

/** The blank value of a node, as the Add buttons and the option switch write it (§8.2 C7, C11). */
function blankOf(node: SchemaNode): unknown {
  if (node.null_ok === true) return null;
  const fields = isObj(node.fields) ? (node.fields as Record<string, SchemaNode>) : {};
  switch (node.type) {
    case "string": return "";
    case "number":
    case "integer": return 0;
    case "boolean": return false;
    case "list": return [];
    case "map":
    case "json": return {};
    case "object": {
      const out: Record<string, unknown> = {};
      for (const name of (node.required as string[] | undefined) ?? []) {
        if (isObj(fields[name])) out[name] = blankOf(fields[name]);
      }
      return out;
    }
    case "tuple": return ((node.items as SchemaNode[]) ?? []).map(blankOf);
    case "any_of": return blankOf(((node.options as SchemaNode[]) ?? [])[0] ?? { type: "json" });
    default: return null;
  }
}

/** A host whose set, remove and reset address a child of base: the write replaces base's whole value. */
function scopedHost(host: FieldHost, base: Path, current: unknown): FieldHost {
  const rel = (p: Path) => p.slice(base.length);
  return {
    ...host,
    set: (p, v) => host.set(base, setAt(current, rel(p), v)),
    remove: (p) => host.set(base, removeAt(current, rel(p))),
    reset: (p) => host.reset(p),
  };
}

/** One config field: its control, label, default mark or reset, help, range and the faults at its path (§8.2). */
export default function Field({ host, path, node: nodeProp, label: labelProp }: Props) {
  const schema = host.schema;
  const node: SchemaNode = nodeProp ?? (schema ? nodeAt(schema, path) : null) ?? { type: "json" };
  const label = labelProp ?? (typeof node.label === "string" ? node.label : String(path[path.length - 1] ?? ""));
  const value = getAt(host.doc, path);
  const shown = value !== undefined ? value : schema ? defaultAt(schema, host.defaultsDoc, path).value : undefined;
  const atDef = schema !== null && atDefault(schema, host.defaultsDoc, host.doc, path);
  const errors = host.faults.filter((f) => sameDocPath(f.path, path));
  const help = typeof node.help === "string" ? node.help : "";
  const showLabel = label !== "" && node.type !== "boolean" && node.type !== "json";
  return (
    <Box data-config-path={JSON.stringify(path)} sx={{ mb: 2 }}>
      <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
        {showLabel && <Typography variant="subtitle2" sx={{ flexGrow: 1 }}>{label}</Typography>}
        {atDef ? (
          <Chip label="default" size="small" variant="outlined" />
        ) : (
          <Button size="small" aria-label={`Reset ${label} to default`} onClick={() => host.reset(path)}>Reset</Button>
        )}
      </Stack>
      <Control host={host} path={path} node={node} label={label} shown={shown} value={value} />
      {help !== "" && <Typography variant="caption" component="div">{help}</Typography>}
      {node.kind === "device" && <Typography variant="caption" component="div">Reaches the board.</Typography>}
      {rangeText(node) !== "" && <Typography variant="caption" component="div">{rangeText(node)}</Typography>}
      {errors.map((f, i) => (
        <Typography key={i} variant="caption" color="error" component="div">{f.message}</Typography>
      ))}
    </Box>
  );
}

function Control(props: ControlProps) {
  const { node } = props;
  if (node.null_ok === true) return <NullableControl {...props} />;
  switch (node.type) {
    case "number":
    case "integer": return <NumberControl {...props} />;
    case "string": return <StringControl {...props} />;
    case "boolean":
      return (
        <FormControlLabel
          control={<Switch checked={props.shown === true} onChange={(e) => props.host.set(props.path, e.target.checked)} />}
          label={props.label}
        />
      );
    case "list": return <ListControl {...props} />;
    case "map": return <MapTable {...props} />;
    case "object": return <ObjectFields {...props} />;
    case "tuple": return <TupleRow {...props} />;
    case "any_of": return <ChoiceControl {...props} />;
    default:
      return <JsonBox label={props.label} value={props.shown} onValid={(v) => props.host.set(props.path, v)} />;
  }
}

function NullableControl({ host, path, node, label, shown, value }: ControlProps) {
  const isNull = value === null;
  const inner: SchemaNode = { ...node, null_ok: false };
  const nullLabel = typeof node.null_label === "string" ? node.null_label : "Not set";
  return (
    <Box>
      <FormControlLabel
        control={
          <Checkbox
            checked={isNull}
            onChange={(e) => host.set(path, e.target.checked ? null : blankOf(inner))}
          />
        }
        label={nullLabel}
      />
      {!isNull && <Control host={host} path={path} node={inner} label={label} shown={shown} value={value} />}
    </Box>
  );
}

function NumberControl({ host, path, node, label, shown }: ControlProps) {
  const integer = node.type === "integer";
  const required = isRequired(host, path);
  const [text, setText] = useState(typeof shown === "number" ? String(shown) : "");
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (typeof shown === "number" && Number(text) !== shown) setText(String(shown));
  }, [shown]);

  const change = (t: string) => {
    setText(t);
    if (t.trim() === "") {
      setError(null);
      if (!required) host.remove(path);
      return;
    }
    if (integer && t.includes(".")) return setError("Enter a whole number.");
    const n = Number(t);
    if (!Number.isFinite(n)) return setError("Enter a number.");
    if (integer && !Number.isInteger(n)) return setError("Enter a whole number.");
    setError(null);
    host.set(path, n);
  };

  const unit = typeof node.unit === "string" ? node.unit : null;
  return (
    <TextField
      fullWidth
      size="small"
      value={text}
      onChange={(e) => change(e.target.value)}
      error={error !== null}
      helperText={error ?? undefined}
      slotProps={{
        htmlInput: { inputMode: integer ? "numeric" : "decimal", "aria-label": label },
        input: { endAdornment: unit ? <InputAdornment position="end">{unit}</InputAdornment> : undefined },
      }}
    />
  );
}

function suggestionsFor(host: FieldHost, name: unknown): string[] {
  const all = host.suggestions as unknown as Record<string, string[] | undefined>;
  return typeof name === "string" ? (all[name] ?? []) : [];
}

function StringControl({ host, path, node, label, shown }: ControlProps) {
  const required = isRequired(host, path);
  const text = typeof shown === "string" ? shown : "";
  const commit = (v: string) => (v === "" && !required ? host.remove(path) : host.set(path, v));
  const options = suggestionsFor(host, node.suggest);
  if (options.length === 0) {
    return (
      <TextField
        fullWidth
        size="small"
        value={text}
        onChange={(e) => commit(e.target.value)}
        slotProps={{ htmlInput: { "aria-label": label } }}
      />
    );
  }
  return (
    <Autocomplete
      freeSolo
      options={options}
      inputValue={text}
      value={text || null}
      onInputChange={(_, v, reason) => {
        if (reason !== "reset") commit(v);
      }}
      onChange={(_, v) => commit(v ?? "")}
      renderInput={(params) => <TextField {...params} size="small" />}
    />
  );
}

function ListControl(props: ControlProps) {
  const itemNode = (props.node.items as SchemaNode | undefined) ?? { type: "string" };
  if (itemNode.type === "object" || itemNode.type === "tuple") return <RowsTable {...props} itemNode={itemNode} />;
  if (["string", "number", "integer"].includes(itemNode.type)) return <ScalarList {...props} itemNode={itemNode} />;
  return <JsonBox label={props.label} value={props.shown} onValid={(v) => props.host.set(props.path, v)} />;
}

function ScalarList({ host, path, node, shown, itemNode }: ControlProps & { itemNode: SchemaNode }) {
  const list = Array.isArray(shown) ? shown.map(String) : [];
  const options = suggestionsFor(host, node.suggest);
  const numeric = itemNode.type !== "string";
  return (
    <Autocomplete
      multiple
      freeSolo
      options={options}
      value={list}
      onChange={(_, vals) => host.set(path, numeric ? vals.map(Number).filter(Number.isFinite) : vals)}
      renderInput={(params) => <TextField {...params} size="small" />}
    />
  );
}

function RowsTable({ host, path, shown, itemNode }: ControlProps & { itemNode: SchemaNode }) {
  const items: unknown[] = Array.isArray(shown) ? shown : [];
  const tuple = itemNode.type === "tuple";
  const cells: [Seg, SchemaNode][] = tuple
    ? ((itemNode.items as SchemaNode[]) ?? []).map((n, j) => [j, n])
    : Object.entries((itemNode.fields as Record<string, SchemaNode> | undefined) ?? {});
  const scoped = scopedHost(host, path, items);
  const move = (i: number, to: number) => {
    if (to < 0 || to >= items.length) return;
    const next = [...items];
    [next[i], next[to]] = [next[to], next[i]];
    host.set(path, next);
  };
  return (
    <Box>
      <Table size="small">
        <TableBody>
          {items.map((_, i) => (
            <TableRow key={i}>
              {cells.map(([seg, n]) => (
                <TableCell key={String(seg)}>
                  <Field host={scoped} path={[...path, i, seg]} node={n} label={tuple ? "" : undefined} />
                </TableCell>
              ))}
              <TableCell>
                <Button size="small" onClick={() => move(i, i - 1)}>Move up</Button>
                <Button size="small" onClick={() => move(i, i + 1)}>Move down</Button>
                <Button size="small" onClick={() => host.set(path, items.filter((__, k) => k !== i))}>Remove</Button>
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      <Button size="small" onClick={() => host.set(path, [...items, blankOf(itemNode)])}>Add</Button>
    </Box>
  );
}

function MapTable({ host, path, node, shown }: ControlProps) {
  const map = isObj(shown) ? shown : {};
  const valueNode: SchemaNode = (node.values as SchemaNode | undefined) ?? { type: "json" };
  const scoped = scopedHost(host, path, map);
  const [key, setKey] = useState("");
  const [error, setError] = useState<string | null>(null);
  const rename = (from: string, to: string) => {
    host.set(path, Object.fromEntries(Object.entries(map).map(([k, v]) => [k === from ? to : k, v])));
  };
  const add = () => {
    const name = key.trim();
    if (name === "") return;
    if (hasOwn(map, name)) return setError("That name is already used.");
    setError(null);
    setKey("");
    host.set(path, { ...map, [name]: blankOf(valueNode) });
  };
  return (
    <Box>
      {Object.keys(map).map((k) => (
        <Stack key={k} direction="row" spacing={1} sx={{ alignItems: "flex-start" }}>
          <MapKeyCell name={k} taken={(n) => hasOwn(map, n)} onRename={(to) => rename(k, to)} />
          <Box sx={{ flexGrow: 1 }}>
            <Field host={scoped} path={[...path, k]} node={valueNode} label={k} />
          </Box>
          <Button size="small" onClick={() => host.set(path, removeAt(map, [k]))}>Remove</Button>
        </Stack>
      ))}
      <Stack direction="row" spacing={1} sx={{ alignItems: "flex-start" }}>
        <TextField
          size="small"
          label="New name"
          value={key}
          onChange={(e) => {
            setKey(e.target.value);
            setError(null);
          }}
          error={error !== null}
          helperText={error ?? undefined}
        />
        <Button size="small" onClick={add}>Add</Button>
      </Stack>
    </Box>
  );
}

/** A map key: edited in local state, committed on blur. A clash or an empty name keeps the old name. */
function MapKeyCell({ name, taken, onRename }: { name: string; taken: (n: string) => boolean; onRename: (to: string) => void }) {
  const [draft, setDraft] = useState(name);
  const [error, setError] = useState<string | null>(null);
  const commit = () => {
    const next = draft.trim();
    if (next === "" || next === name) {
      setDraft(name);
      setError(null);
      return;
    }
    if (taken(next)) {
      setDraft(name);
      setError("That name is already used.");
      return;
    }
    setError(null);
    onRename(next);
  };
  return (
    <TextField
      size="small"
      value={draft}
      onChange={(e) => {
        setDraft(e.target.value);
        setError(null);
      }}
      onBlur={commit}
      error={error !== null}
      helperText={error ?? undefined}
      slotProps={{ htmlInput: { "aria-label": "Name" } }}
    />
  );
}

function ObjectFields({ host, path, node, shown }: ControlProps) {
  const fields = (node.fields as Record<string, SchemaNode> | undefined) ?? {};
  const obj = isObj(shown) ? shown : {};
  const extraKeys = Object.keys(obj).filter((k) => !hasOwn(fields, k));
  const known = Object.fromEntries(Object.entries(obj).filter(([k]) => hasOwn(fields, k)));
  const extras = Object.fromEntries(extraKeys.map((k) => [k, obj[k]]));
  return (
    <Box>
      {Object.entries(fields).map(([name, n]) => (
        <Field key={name} host={host} path={[...path, name]} node={n} />
      ))}
      {extraKeys.length > 0 && (
        <JsonBox
          label="Other fields"
          value={extras}
          onValid={(v) => {
            if (isObj(v)) host.set(path, { ...known, ...v });
          }}
        />
      )}
    </Box>
  );
}

function TupleRow({ host, path, node, shown }: ControlProps) {
  const items = (node.items as SchemaNode[] | undefined) ?? [];
  const arr = Array.isArray(shown) ? shown : items.map(blankOf);
  const scoped = scopedHost(host, path, arr);
  return (
    <Stack direction="row" spacing={1}>
      {items.map((n, j) => (
        <Field key={j} host={scoped} path={[...path, j]} node={n} label="" />
      ))}
    </Stack>
  );
}

function ChoiceControl({ host, path, node, label, shown, value }: ControlProps) {
  const options = (node.options as SchemaNode[] | undefined) ?? [];
  const fits = options.findIndex((o) => faultsOf(o, shown, path, {}).length === 0);
  const [choice, setChoice] = useState(fits < 0 ? 0 : fits);
  const option = options[choice];
  return (
    <Box>
      <TextField
        select
        size="small"
        label="Form"
        value={choice}
        onChange={(e) => {
          const i = Number(e.target.value);
          setChoice(i);
          host.set(path, blankOf(options[i]));
        }}
      >
        {options.map((o, i) => (
          <MenuItem key={i} value={i}>{typeof o.label === "string" ? o.label : o.type}</MenuItem>
        ))}
      </TextField>
      {option !== undefined && <Control host={host} path={path} node={option} label={label} shown={shown} value={value} />}
    </Box>
  );
}

/** A JSON text box: a parse failure keeps the old value and shows the error (C12). */
function JsonBox({ label, value, onValid }: { label: string; value: unknown; onValid: (v: unknown) => void }) {
  const [text, setText] = useState(pretty(value));
  const [error, setError] = useState<string | null>(null);
  const valueKey = JSON.stringify(value) ?? "";
  useEffect(() => {
    setText(pretty(value));
    setError(null);
  }, [valueKey]);
  return (
    <TextField
      fullWidth
      multiline
      minRows={3}
      label={label}
      value={text}
      error={error !== null}
      helperText={error ?? undefined}
      onChange={(e) => {
        const t = e.target.value;
        setText(t);
        let parsed: unknown;
        try {
          parsed = JSON.parse(t);
        } catch {
          setError("Not valid JSON.");
          return;
        }
        setError(null);
        onValid(parsed);
      }}
      slotProps={{ htmlInput: { style: { fontFamily: "monospace" } } }}
    />
  );
}
