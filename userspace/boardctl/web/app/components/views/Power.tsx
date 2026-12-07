"use client";

import { useMemo } from "react";
import { Alert, Box, Chip, LinearProgress, Stack, Table, TableBody, TableCell, TableHead, TableRow, Typography } from "@mui/material";
import { splitName } from "@/lib/board-model";
import { configOf, powerModel, withUnit, wholeOrDash } from "@/lib/pages-model";
import { usePoll } from "@/components/usePoll";
import { Panel } from "./Panel";

export default function Power() {
  const status = usePoll("/api/board/status");
  const list = usePoll("/api/board/list");
  const config = usePoll("/api/board/config", null);
  const m = useMemo(
    () => powerModel(status.data, list.data, configOf(config.data).doc),
    [status.data, list.data, config.data],
  );
  const stale = status.stale || list.stale;
  return (
    <Box>
      <Stack direction="row" spacing={1} sx={{ mb: 2, alignItems: "center" }}>
        <Chip size="small" label={`budget ${m.state}`} />
        {stale && <Chip size="small" color="warning" label="stale" />}
      </Stack>
      <Alert severity="info" sx={{ mb: 2 }}>{m.reason}</Alert>
      <Panel title="Split">
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>Name</TableCell>
              <TableCell align="right">Limit</TableCell>
              <TableCell align="right">Draw</TableCell>
              <TableCell sx={{ width: "40%" }} />
            </TableRow>
          </TableHead>
          <TableBody>
            {m.rows.map((r) => (
              <TableRow key={r.key}>
                <TableCell>{splitName(r.key)}</TableCell>
                <TableCell align="right">{withUnit(wholeOrDash(r.limit), " W")}</TableCell>
                <TableCell align="right">{withUnit(wholeOrDash(r.draw), " W")}</TableCell>
                <TableCell>
                  {r.limit !== null && r.draw !== null && r.limit > 0 ? (
                    <LinearProgress variant="determinate" value={Math.min(100, (r.draw / r.limit) * 100)} />
                  ) : null}
                </TableCell>
              </TableRow>
            ))}
            <TableRow>
              <TableCell>B70 · not in budget</TableCell>
              <TableCell align="right">{withUnit(wholeOrDash(m.b70.limit), " W")}</TableCell>
              <TableCell align="right">{withUnit(wholeOrDash(m.b70.draw), " W")}</TableCell>
              <TableCell>
                {m.b70.limit !== null && m.b70.draw !== null && m.b70.limit > 0 ? (
                  <LinearProgress variant="determinate" value={Math.min(100, (m.b70.draw / m.b70.limit) * 100)} />
                ) : null}
              </TableCell>
            </TableRow>
          </TableBody>
        </Table>
      </Panel>
      <Typography variant="body2">{`Sum ${wholeOrDash(m.boardDraw)} W of ${wholeOrDash(m.limitSum)} W`}</Typography>
      <Typography variant="body2">
        {m.cap === null ? "no budget_w in the config entry" : `budget_w ${Math.round(m.cap)} W`}
      </Typography>
    </Box>
  );
}
