import type { ReactNode } from "react";
import { Box, Button, Stack, Table, TableBody, TableCell, TableContainer, TableHead, TableRow, Typography } from "@mui/material";
import { StatePill } from "@/components/kit/chips";
import { GradientBar } from "@/components/kit/GradientMeter";
import { DASH, type ActuatorRow } from "@/lib/board-model";
import type { DialogMode } from "@/lib/set-dialog";
import { MONO, TEXT } from "@/lib/tokens";

/** Where the value sits in its range, when the row has a numeric value, min and max. */
function RangeBar({ row: r }: { row: ActuatorRow }) {
  if (typeof r.value !== "number" || typeof r.min !== "number" || typeof r.max !== "number" || r.max <= r.min) return null;
  return (
    <Box data-range-bar="" sx={{ mt: 0.5 }}>
      <GradientBar pct={((r.value - r.min) / (r.max - r.min)) * 100} gradient="power" height={4} />
    </Box>
  );
}

/** Actuators with Set and Clear. Every button opens the core's Set/Clear dialog; nothing is sent from here. */
export function ActuatorTable({
  rows, onOpen, renderNow, compact, onCurve, curveLabel,
}: {
  rows: ActuatorRow[];
  onOpen: (mode: DialogMode, row: ActuatorRow) => void;
  renderNow?: (row: ActuatorRow) => ReactNode;
  compact?: boolean;  // a narrow card: one stacked row per key, since eight fixed columns clip at card width
} & (
  // With onCurve every row offers the curve button after Clear, labelled per key by curveLabel (spec §5).
  | { onCurve: (row: ActuatorRow) => void; curveLabel: (key: string) => string }
  | { onCurve?: undefined; curveLabel?: undefined }
)) {
  if (rows.length === 0) return <Typography variant="body2" color="textSecondary">No actuators listed.</Typography>;
  if (compact) {
    return (
      <Stack divider={<Box sx={{ borderTop: 1, borderColor: "divider" }} />} spacing={0.75}>
        {rows.map((r) => {
          const slash = r.key.indexOf("/");
          return (
            <Box key={r.key} data-actuator-row="">
              <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                <Typography title={r.key} variant="body2"
                  sx={{ fontFamily: MONO, flex: 1, minWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                  {slash >= 0 ? r.key.slice(slash + 1) : r.key}
                </Typography>
                {r.source === DASH ? null : <StatePill state={r.source} />}
              </Box>
              <Box sx={{ display: "flex", alignItems: "center", gap: 1.5 }}>
                <Typography variant="body2" sx={{ fontWeight: 600 }}>{renderNow ? renderNow(r) : r.now}</Typography>
                <Typography variant="caption" color="textSecondary" sx={{ flex: 1, minWidth: 0 }}>
                  target {r.target} · stock {r.stock} · {r.range}
                </Typography>
                <Button variant="outlined" size="small" onClick={() => onOpen("set", r)}>Set</Button>
                <Button variant="text" size="small" color="inherit" onClick={() => onOpen("clear", r)}>Clear</Button>
                {onCurve && <Button variant="text" size="small" color="inherit" onClick={() => onCurve(r)}>{curveLabel(r.key)}</Button>}
              </Box>
              <RangeBar row={r} />
            </Box>
          );
        })}
      </Stack>
    );
  }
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
            {onCurve && <TableCell />}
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
                  <RangeBar row={r} />
                </TableCell>
                <TableCell>{r.source === DASH ? DASH : <StatePill state={r.source} />}</TableCell>
                <TableCell><Button variant="outlined" size="small" onClick={() => onOpen("set", r)}>Set</Button></TableCell>
                <TableCell><Button variant="text" size="small" color="inherit" onClick={() => onOpen("clear", r)}>Clear</Button></TableCell>
                {onCurve && <TableCell><Button variant="text" size="small" color="inherit" onClick={() => onCurve(r)}>{curveLabel(r.key)}</Button></TableCell>}
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
    </TableContainer>
  );
}
