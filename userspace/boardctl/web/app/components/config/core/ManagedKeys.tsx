"use client";

import { Autocomplete, Box, Switch, Table, TableBody, TableCell, TableHead, TableRow, TextField, Typography } from "@mui/material";
import { Panel } from "@/components/views/Panel";
import Field from "@/components/config/Field";
import type { ConfigDraft } from "@/components/config/useConfigDraft";
import { managedRows, type ManagedRow } from "@/lib/config-core";
import { asObject } from "@/lib/board-model";
import { BUDGET_GROUP, boundsOf } from "@/lib/pages-model";

/** Managed keys and targets: the keys boardctl drives, each with its stored target, its live value and its range (spec §8.7). */
export default function ManagedKeys({ draft }: { draft: ConfigDraft }) {
  const stored = asObject(draft.doc).manage;
  const manage = Array.isArray(stored) ? stored.map(String) : [];
  const rows = managedRows(draft.doc, draft.list);
  const listed = new Set(rows.map((r) => r.key));

  const setManage = (next: string[]) => draft.set(["manage"], next);
  const toggle = (row: ManagedRow, on: boolean) => {
    const group = row.budget ? [...BUDGET_GROUP] : [row.key];
    setManage(on ? [...manage, ...group.filter((k) => !manage.includes(k))] : manage.filter((k) => !group.includes(k)));
  };
  const addKey = (key: string) => {
    const name = key.trim();
    if (name !== "" && !manage.includes(name)) setManage([...manage, name]);
  };

  return (
    <Panel title="Managed keys and targets">
      <Box data-config-path={JSON.stringify(["manage"])}>
        <Typography variant="body2" sx={{ mb: 1 }}>
          boardctl drives only the keys listed here. Everything else stays with its BIOS, firmware or driver.
        </Typography>
        <Box data-config-path={JSON.stringify(["targets"])}>
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell>Key</TableCell>
                <TableCell>Managed</TableCell>
                <TableCell>Stored target</TableCell>
                <TableCell>Now</TableCell>
                <TableCell>Range</TableCell>
                <TableCell>
                  <Box data-config-path={JSON.stringify(["overrides"])}>Budget override</Box>
                </TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {rows.map((row) => {
                const bounds = boundsOf(draft.list, row.key);
                const outside = row.target !== null && bounds !== null && (row.target < bounds.min || row.target > bounds.max);
                return (
                  <TableRow key={row.key}>
                    <TableCell>{row.key}</TableCell>
                    <TableCell>
                      <Switch
                        checked={row.managed}
                        onChange={(e) => toggle(row, e.target.checked)}
                        slotProps={{ input: { "aria-label": `Managed ${row.key}` } }}
                      />
                    </TableCell>
                    <TableCell>
                      {row.budget ? (
                        <Typography variant="caption">set by the power budget</Typography>
                      ) : (
                        <>
                          <Field host={draft} path={["targets", row.key]} label="" />
                          {outside && <Typography variant="caption" component="div">outside the range the device reports</Typography>}
                        </>
                      )}
                    </TableCell>
                    <TableCell>{row.now}</TableCell>
                    <TableCell>{row.range}</TableCell>
                    <TableCell>
                      {row.budget && <Field host={draft} path={["overrides", row.key]} label="" />}
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </Box>
        <Autocomplete
          freeSolo
          sx={{ mt: 2 }}
          options={draft.suggestions.actuators.filter((k) => !listed.has(k))}
          value={null}
          onChange={(_, v) => { if (typeof v === "string") addKey(v); }}
          renderInput={(params) => <TextField {...params} size="small" label="Add a key" />}
        />
      </Box>
    </Panel>
  );
}
