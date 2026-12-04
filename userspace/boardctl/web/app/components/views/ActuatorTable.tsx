import { Button, Table, TableBody, TableCell, TableHead, TableRow, Typography } from "@mui/material";
import type { ActuatorRow } from "@/lib/board-model";
import type { DialogMode } from "@/lib/set-dialog";

/** Actuators with Set and Clear. Every button opens the core's Set/Clear dialog; nothing is sent from here. */
export function ActuatorTable({ rows, onOpen }: { rows: ActuatorRow[]; onOpen: (mode: DialogMode, row: ActuatorRow) => void }) {
  if (rows.length === 0) return <Typography variant="body2" color="text.secondary">No actuators listed.</Typography>;
  return (
    <Table size="small">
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
        {rows.map((r) => (
          <TableRow key={r.key}>
            <TableCell>{r.key}</TableCell>
            <TableCell align="right">{r.now}</TableCell>
            <TableCell align="right">{r.target}</TableCell>
            <TableCell align="right">{r.stock}</TableCell>
            <TableCell>{r.range}</TableCell>
            <TableCell>{r.source}</TableCell>
            <TableCell><Button size="small" onClick={() => onOpen("set", r)}>Set</Button></TableCell>
            <TableCell><Button size="small" onClick={() => onOpen("clear", r)}>Clear</Button></TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}
