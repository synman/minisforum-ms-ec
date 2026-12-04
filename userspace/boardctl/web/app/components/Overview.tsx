"use client";

import { useMemo } from "react";
import { Alert, Box, Button, Card, CardContent, Chip, LinearProgress, Stack, Table, TableBody, TableCell, TableHead, TableRow, Typography } from "@mui/material";
import { DataGrid, type GridColDef } from "@mui/x-data-grid";
import { DASH, overview, type ActuatorRow } from "@/lib/board-model";
import SetDialog from "./SetDialog";
import { usePoll } from "./usePoll";
import { useBoardWrite } from "./useBoardWrite";

function celsius(v: number | null): string {
  return v === null ? DASH : `${v} °C`;
}

function watts(v: number | null): string {
  return v === null ? DASH : `${v} W`;
}

function Stat({ label, value, sub }: { label: string; value: string; sub: string }) {
  return (
    <Card variant="outlined" sx={{ flex: 1, minWidth: 180 }}>
      <CardContent>
        <Typography variant="caption" color="text.secondary">{label}</Typography>
        <Typography variant="h5">{value}</Typography>
        <Typography variant="caption" color="text.secondary">{sub}</Typography>
      </CardContent>
    </Card>
  );
}

export default function Overview() {
  const status = usePoll("/api/board/status");
  const list = usePoll("/api/board/list");
  const model = useMemo(() => overview(status.data, list.data), [status.data, list.data]);
  const stale = status.stale || list.stale;
  const { dialog, notice, open, onEvent } = useBoardWrite(model.actuators);

  const columns: GridColDef<ActuatorRow>[] = [
    { field: "key", headerName: "Key", flex: 1.4 },
    { field: "now", headerName: "Now", flex: 0.6 },
    { field: "target", headerName: "Target", flex: 0.6 },
    { field: "stock", headerName: "Stock", flex: 0.6 },
    { field: "range", headerName: "Range", flex: 0.9 },
    { field: "source", headerName: "Source", flex: 0.9 },
    {
      field: "set",
      headerName: "Set",
      sortable: false,
      filterable: false,
      renderCell: (p) => <Button size="small" onClick={() => open("set", p.row)}>Set</Button>,
    },
    {
      field: "clear",
      headerName: "Clear",
      sortable: false,
      filterable: false,
      renderCell: (p) => <Button size="small" onClick={() => open("clear", p.row)}>Clear</Button>,
    },
  ];

  const now = new Date().toLocaleTimeString("en-US", { timeZone: "America/New_York", hour: "numeric", minute: "2-digit" });

  return (
    <Box>
      <Stack direction="row" spacing={1} sx={{ mb: 2, flexWrap: "wrap", alignItems: "center" }}>
        <Chip size="small" color="success" label={`running ${model.pluginsRunning}/${model.pluginsTotal}`} />
        {model.pluginsFaulted > 0 && <Chip size="small" color="error" label={`faulted ${model.pluginsFaulted}`} />}
        <Chip size="small" label={`budget ${model.budgetState}`} />
        <Chip size="small" color={model.tripped ? "error" : "default"} label={model.tripped ?? "no trip"} />
        {stale && <Chip size="small" color="warning" label="stale" />}
        <Box sx={{ flex: 1 }} />
        <Typography variant="caption" color="text.secondary">{now} ET</Typography>
      </Stack>
      {notice && <Alert severity={notice === "Sent." ? "success" : "error"} sx={{ mb: 2 }}>{notice}</Alert>}

      <Stack direction="row" spacing={2} sx={{ mb: 2, flexWrap: "wrap" }}>
        <Stat label="Board draw" value={watts(model.boardDraw)} sub="GPU and CPU package readings" />
        <Stat label="CPU package" value={celsius(model.cpuPackageC)} sub="ec/temp_cpu" />
        <Stat label="Hottest GPU" value={celsius(model.hottestGpuC)} sub="Blackwell, Ada and B70 temperatures" />
        <Stat
          label="EcoFlow input"
          value={watts(model.ecoflowInputW)}
          sub={model.ecoflowBatteryPct === null ? DASH : `battery ${model.ecoflowBatteryPct}%`}
        />
      </Stack>

      <Stack direction={{ xs: "column", md: "row" }} spacing={2} sx={{ mb: 2 }}>
        <Card variant="outlined" sx={{ flex: 1 }}>
          <CardContent>
            <Typography variant="subtitle2">Power budget split</Typography>
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>Key</TableCell>
                  <TableCell align="right">Limit</TableCell>
                  <TableCell align="right">Draw</TableCell>
                  <TableCell sx={{ width: "40%" }} />
                </TableRow>
              </TableHead>
              <TableBody>
                {model.splits.map((s) => (
                  <TableRow key={s.key}>
                    <TableCell>{s.key}</TableCell>
                    <TableCell align="right">{s.limit === null ? DASH : `${s.limit} W`}</TableCell>
                    <TableCell align="right">{s.draw === null ? DASH : `${s.draw} W`}</TableCell>
                    <TableCell>
                      {s.limit !== null && s.draw !== null && s.limit > 0 ? (
                        <LinearProgress variant="determinate" value={Math.min(100, (s.draw / s.limit) * 100)} />
                      ) : null}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </CardContent>
        </Card>
        <Card variant="outlined" sx={{ flex: 1 }}>
          <CardContent>
            <Typography variant="subtitle2">Fans</Typography>
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>Fan</TableCell>
                  <TableCell align="right">RPM</TableCell>
                  <TableCell align="right">PWM</TableCell>
                  <TableCell>Driven by</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {model.fans.map((f) => (
                  <TableRow key={f.name}>
                    <TableCell>{f.name}</TableCell>
                    <TableCell align="right">{f.rpm}</TableCell>
                    <TableCell align="right">{f.pwm}</TableCell>
                    <TableCell>{f.drivenBy}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </CardContent>
        </Card>
      </Stack>

      <Card variant="outlined">
        <CardContent>
          <Typography variant="subtitle2" sx={{ mb: 1 }}>Actuators</Typography>
          <DataGrid<ActuatorRow>
            rows={model.actuators}
            columns={columns}
            hideFooter
            disableRowSelectionOnClick
            autoHeight
            density="compact"
          />
        </CardContent>
      </Card>

      <SetDialog state={dialog} onEvent={onEvent} />
    </Box>
  );
}
