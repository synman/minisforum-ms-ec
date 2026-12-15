"use client";

import { useEffect, useRef, useState } from "react";
import {
  Alert, Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, Table, TableBody, TableCell, TableHead, TableRow, Typography,
} from "@mui/material";
import { changeRows, changeWarnings } from "@/lib/config-diff";
import { pathText } from "@/lib/config-schema";
import { canonicalJson } from "@/lib/board-model";
import { isStaleRefusal } from "@/lib/pages-model";
import { TEXT } from "@/lib/tokens";
import { sendBoardWrite } from "@/components/useBoardWrite";
import type { ConfigDraft } from "@/components/config/useConfigDraft";

/** The review dialog: every change before and after, its warnings, and the one config_put behind Confirm (spec §8.5). */
export default function ConfigChanges({ open, draft, onClose }: { open: boolean; draft: ConfigDraft; onClose: () => void }) {
  const [sending, setSending] = useState(false);
  const [refused, setRefused] = useState<string | null>(null);
  const fired = useRef(false);

  useEffect(() => {
    if (open) {
      fired.current = false;
      setSending(false);
      setRefused(null);
    }
  }, [open]);

  if (draft.schema === null) return null;
  const schema = draft.schema;
  const rows = changeRows(schema, draft.base, draft.doc);
  const warnings = changeWarnings(schema, draft.base, draft.doc, draft.defaultsDoc);

  const confirm = async () => {
    if (fired.current) return;
    fired.current = true;
    setSending(true);
    const result = await sendBoardWrite(canonicalJson({ op: "config_put", doc: draft.doc, expect: draft.expect }));
    setSending(false);
    if (result.ok) {
      onClose();
      draft.saved();
      draft.notify("Config saved.", true);
      return;
    }
    if (isStaleRefusal(result.error)) {
      onClose();
      draft.reload();
      draft.notify("The config changed since it was read. Your changes are kept. Review them again.", false);
      return;
    }
    setRefused(result.error ?? "the write was refused");
  };

  return (
    <Dialog open={open} onClose={onClose} fullWidth maxWidth="md">
      <DialogTitle>Review changes</DialogTitle>
      <DialogContent>
        {warnings.length > 0 && (
          <Alert severity="warning" sx={{ mb: 2 }}>
            {warnings.map((w) => <Box key={w}>{w}</Box>)}
          </Alert>
        )}
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>Setting</TableCell>
              <TableCell>Now stored</TableCell>
              <TableCell>After saving</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map((row) => (
              <TableRow key={pathText(row.path)}>
                <TableCell>{row.label}</TableCell>
                <TableCell>{row.before}</TableCell>
                <TableCell sx={row.kind === "removed" ? { color: TEXT.secondary } : undefined}>{row.after}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
        {refused !== null && <Typography color="error" variant="body2" sx={{ mt: 2 }}>{`Not saved: ${refused}`}</Typography>}
      </DialogContent>
      <DialogActions>
        {refused === null ? (
          <>
            <Button onClick={onClose} disabled={sending}>Cancel</Button>
            <Button variant="contained" onClick={() => { void confirm(); }} disabled={sending}>Confirm</Button>
          </>
        ) : (
          <Button onClick={onClose}>Close</Button>
        )}
      </DialogActions>
    </Dialog>
  );
}
