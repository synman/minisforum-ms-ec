"use client";

import { useMemo } from "react";
import { Box, Table, TableBody, TableCell, TableHead, TableRow, Typography } from "@mui/material";
import { alertRows, configOf } from "@/lib/pages-model";
import { usePoll } from "@/components/usePoll";
import { Panel } from "./Panel";

export default function Alerts() {
  const config = usePoll("/api/board/config", null);
  const rows = useMemo(() => alertRows(configOf(config.data).doc), [config.data]);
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
    </Panel>
  );
}

