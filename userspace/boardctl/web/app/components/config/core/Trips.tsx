"use client";

import { Autocomplete, Box, Button, Table, TableBody, TableCell, TableHead, TableRow, TextField, Typography } from "@mui/material";
import { Panel } from "@/components/views/Panel";
import Field from "@/components/config/Field";
import type { ConfigDraft } from "@/components/config/useConfigDraft";
import { asObject, DASH, finiteNumber } from "@/lib/board-model";

type Obj = Record<string, unknown>;

/** The same map with one key renamed in place, or null when the new name is empty or already taken. */
function renamed(map: Obj, from: string, to: string): Obj | null {
  const name = to.trim();
  if (name === "" || name === from) return null;
  if (Object.prototype.hasOwnProperty.call(map, name)) return null;
  return Object.fromEntries(Object.entries(map).map(([k, v]) => [k === from ? name : k, v]));
}

/** Thermal trips: the limit per reading, the trip timings, and the readings each managed key depends on (spec §8.7). */
export default function Trips({ draft }: { draft: ConfigDraft }) {
  const doc = asObject(draft.doc);
  const trips = asObject(doc.trips);
  const inputs = asObject(doc.inputs);
  const readings = asObject(asObject(draft.list).readings);
  const manage = Array.isArray(doc.manage) ? doc.manage.map(String) : [];

  const renameTrip = (from: string, to: string) => {
    const next = renamed(trips, from, to);
    if (next !== null) draft.set(["trips"], next);
  };
  const addTrip = (name: string) => {
    if (name.trim() !== "" && !Object.prototype.hasOwnProperty.call(trips, name.trim())) draft.set(["trips", name.trim()], 0);
  };
  const renameInput = (from: string, to: string) => {
    const next = renamed(inputs, from, to);
    if (next !== null) draft.set(["inputs"], next);
  };
  const addInput = (key: string) => {
    if (key.trim() !== "" && !Object.prototype.hasOwnProperty.call(inputs, key.trim())) draft.set(["inputs", key.trim()], []);
  };

  return (
    <Panel title="Thermal trips">
      <Typography variant="body2" sx={{ mb: 1 }}>
        When a reading reaches its limit, every managed fan goes to full and the power budget is handed back.
      </Typography>
      <Box data-config-path={JSON.stringify(["trips"])}>
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>Reading</TableCell>
              <TableCell>Limit</TableCell>
              <TableCell>Now</TableCell>
              <TableCell>Remove</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {Object.keys(trips).map((name) => {
              const now = finiteNumber(readings[name]);
              return (
                <TableRow key={name}>
                  <TableCell>
                    <Autocomplete
                      freeSolo
                      disableClearable
                      options={draft.suggestions.readings}
                      value={name}
                      onChange={(_, v) => renameTrip(name, String(v))}
                      renderInput={(params) => <TextField {...params} size="small" />}
                    />
                  </TableCell>
                  <TableCell>
                    <Field host={draft} path={["trips", name]} label="" node={{ type: "number", unit: "°C" }} />
                  </TableCell>
                  <TableCell>{now === null ? DASH : String(now)}</TableCell>
                  <TableCell>
                    <Button size="small" onClick={() => draft.remove(["trips", name])}>Remove</Button>
                  </TableCell>
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      </Box>
      <Autocomplete
        freeSolo
        sx={{ mt: 1, mb: 2 }}
        options={draft.suggestions.readings.filter((r) => !Object.prototype.hasOwnProperty.call(trips, r))}
        value={null}
        onChange={(_, v) => { if (typeof v === "string") addTrip(v); }}
        renderInput={(params) => <TextField {...params} size="small" label="Add a trip" />}
      />
      <Field host={draft} path={["trip_hysteresis"]} />
      <Field host={draft} path={["trip_clear_ticks"]} />
      <Box data-config-path={JSON.stringify(["inputs"])}>
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>Key</TableCell>
              <TableCell>Readings it needs</TableCell>
              <TableCell>Remove</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {Object.keys(inputs).map((name) => (
              <TableRow key={name}>
                <TableCell>
                  <Autocomplete
                    freeSolo
                    disableClearable
                    options={manage}
                    value={name}
                    onChange={(_, v) => renameInput(name, String(v))}
                    renderInput={(params) => <TextField {...params} size="small" />}
                  />
                </TableCell>
                <TableCell>
                  <Field
                    host={draft}
                    path={["inputs", name]}
                    label=""
                    node={{ type: "list", items: { type: "string" }, suggest: "readings" }}
                  />
                </TableCell>
                <TableCell>
                  <Button size="small" onClick={() => draft.remove(["inputs", name])}>Remove</Button>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </Box>
      <Autocomplete
        freeSolo
        sx={{ mt: 1 }}
        options={manage.filter((k) => !Object.prototype.hasOwnProperty.call(inputs, k))}
        value={null}
        onChange={(_, v) => { if (typeof v === "string") addInput(v); }}
        renderInput={(params) => <TextField {...params} size="small" label="Add a key" />}
      />
    </Panel>
  );
}
