import type { ReactNode } from "react";
import { Box, Button, LinearProgress, Table, TableBody, TableCell, TableContainer, TableHead, TableRow, Typography } from "@mui/material";
import { StatePill } from "@/components/kit/chips";
import { DASH, type ActuatorRow } from "@/lib/board-model";
import type { DialogMode } from "@/lib/set-dialog";
import { MONO, TEXT } from "@/lib/tokens";

/** Actuators with Set and Clear. Every button opens the core's Set/Clear dialog; nothing is sent from here. */
export function ActuatorTable({
  rows, onOpen, renderNow,
}: {
  rows: ActuatorRow[];
  onOpen: (mode: DialogMode, row: ActuatorRow) => void;
  renderNow?: (row: ActuatorRow) => ReactNode;
}) {
  if (rows.length === 0) return <Typography variant="body2" color="textSecondary">No actuators listed.</Typography>;
  return (
    <TableContainer>
      <Table size="small" sx={{ tableLayout: "fixed", width: "100%" }}>
        <TableHead>
          <TableRow>
            <TableCell>Key</TableCell>
            <TableCell align="right">Now</TableCell>
            <TableCell align="right">Target</TableCell>
            <TableCell align="right">Stock</TableCell>
            <TableCell>Range</TableCell>
            <TableCell>Source</TableCell>
            <TableCell />
            <TableCell />
          </TableRow>
        </TableHead>
        <TableBody>
          {rows.map((r) => {
            const slash = r.key.indexOf("/");
            const prefix = slash >= 0 ? r.key.slice(0, slash + 1) : "";
            const rest = r.key.slice(prefix.length);
            return (
              <TableRow key={r.key}>
                <TableCell title={r.key} sx={{ fontFamily: MONO, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                  <Box component="span" sx={{ color: TEXT.secondary }}>{prefix}</Box>
                  <Box component="span" sx={{ color: TEXT.primary }}>{rest}</Box>
                </TableCell>
                <TableCell align="right" sx={{ fontWeight: 600 }}>{renderNow ? renderNow(r) : r.now}</TableCell>
                <TableCell align="right">{r.target}</TableCell>
                <TableCell align="right">{r.stock}</TableCell>
                <TableCell>
                  {r.range}
                  {typeof r.value === "number" && typeof r.min === "number" && typeof r.max === "number" && r.max > r.min ? (
                    <LinearProgress
                      aria-hidden variant="determinate" sx={{ height: 4, mt: 0.5 }}
                      value={((r.value - r.min) / (r.max - r.min)) * 100}
                    />
                  ) : null}
                </TableCell>
                <TableCell>{r.source === DASH ? DASH : <StatePill state={r.source} />}</TableCell>
                <TableCell><Button variant="outlined" size="small" onClick={() => onOpen("set", r)}>Set</Button></TableCell>
                <TableCell><Button variant="text" size="small" color="inherit" onClick={() => onOpen("clear", r)}>Clear</Button></TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
    </TableContainer>
  );
}
