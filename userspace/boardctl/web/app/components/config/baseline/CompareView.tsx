"use client";

import {
  Button, Dialog, DialogActions, DialogContent, DialogTitle, Table, TableBody, TableCell, TableHead, TableRow,
} from "@mui/material";
import { changeRows } from "@/lib/config-diff";
import { versionWhen } from "@/lib/config-baseline";
import type { ConfigDraft } from "@/components/config/useConfigDraft";

export type StoredVersion = { ts: number; doc: unknown };

/** One stored version against the stored config: the settings that differ, in that version and now (spec §8.7). */
export default function CompareView({ draft, version, onClose }: { draft: ConfigDraft; version: StoredVersion | null; onClose: () => void }) {
  if (version === null || draft.schema === null) return null;
  const rows = changeRows(draft.schema, version.doc, draft.base);
  return (
    <Dialog open onClose={onClose} fullWidth maxWidth="md">
      <DialogTitle>{`Saved ${versionWhen(version.ts)} compared with the stored config`}</DialogTitle>
      <DialogContent>
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>Setting</TableCell>
              <TableCell>In that version</TableCell>
              <TableCell>Stored now</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map((row) => (
              <TableRow key={JSON.stringify(row.path)}>
                <TableCell>{row.label}</TableCell>
                <TableCell>{row.before}</TableCell>
                <TableCell>{row.after}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Close</Button>
      </DialogActions>
    </Dialog>
  );
}
