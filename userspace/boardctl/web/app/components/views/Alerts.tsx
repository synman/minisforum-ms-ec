"use client";

import { useMemo } from "react";
import { Box, Table, TableBody, TableCell, TableHead, TableRow, Typography } from "@mui/material";
import { alertRows, configOf, journalLine, journalRows } from "@/lib/pages-model";
import { usePoll } from "@/components/usePoll";
import { Panel } from "./Panel";

const SENDER_CAPTION = "The events the alert sender sends, read from the daemon journal. The sender keeps no record of its own sends.";

export default function Alerts() {
  const config = usePoll("/api/board/config", null);
  const journal = usePoll("/api/board/journal");
  const rows = useMemo(() => alertRows(configOf(config.data).doc), [config.data]);
  const events = useMemo(
    () =>
      (journalRows(journal.data) ?? [])
        .filter((e) => e.event === "trip" || (e.event === "plugin" && e.new === "faulted"))
        .slice(0, 20),
    [journal.data],
  );
  return (
    <Panel title="Alert rules (read-only)">
      {rows.length === 0 ? (
        <Typography variant="body2" color="text.secondary">No alert rules in the config entry.</Typography>
      ) : (
        <Box>
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell>Rule</TableCell>
                <TableCell>Value</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {rows.map((r) => (
                <TableRow key={r.name}>
                  <TableCell>{r.name}</TableCell>
                  <TableCell sx={{ wordBreak: "break-all" }}>{r.rule}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </Box>
      )}
      <Typography variant="subtitle2" sx={{ mt: 2 }}>Recent alert events</Typography>
      <Typography variant="caption" color="text.secondary" component="div" sx={{ mb: 1 }}>{SENDER_CAPTION}</Typography>
      {events.length === 0 ? (
        <Typography variant="body2" color="text.secondary">none in the journal</Typography>
      ) : (
        events.map((e, i) => (
          <Typography key={i} variant="body2" sx={{ fontFamily: "monospace", fontSize: 12 }}>{journalLine(e)}</Typography>
        ))
      )}
    </Panel>
  );
}
