"use client";

import { useMemo, useState } from "react";
import { Alert, Box, Button, Card, CardContent, Chip, LinearProgress, Stack, Table, TableBody, TableCell, TableHead, TableRow, ToggleButton, ToggleButtonGroup, Typography } from "@mui/material";
import { Gauge } from "@mui/x-charts/Gauge";
import { DataGrid, type GridColDef } from "@mui/x-data-grid";
import { DASH, finiteNumber, overview, splitName, type ActuatorRow } from "@/lib/board-model";
import { configOf } from "@/lib/pages-model";
import SetDialog from "./SetDialog";
import { usePoll } from "./usePoll";
import { useBoardWrite } from "./useBoardWrite";

function celsius(v: number | null): string {
  return v === null ? DASH : `${Math.round(v)} °C`;
}

function watts(v: number | null): string {
  return v === null ? DASH : `${Math.round(v)} W`;
}

function whole(v: number | null): string {
  return v === null ? DASH : String(Math.round(v));
}

type GaugeValue = { value: number; max: number } | null;

function Stat({ label, value, sub, gauge }: { label: string; value: string; sub: string; gauge: GaugeValue }) {
  return (
    <Card variant="outlined" sx={{ flex: 1, minWidth: 180 }}>
      <CardContent>
        <Typography variant="caption" color="text.secondary">{label}</Typography>
        <Typography variant="h5">{value}</Typography>
        <Typography variant="caption" color="text.secondary">{sub}</Typography>
        {gauge && <Gauge value={gauge.value} valueMin={0} valueMax={gauge.max} width={160} height={110} />}
      </CardContent>
    </Card>
  );
}

export default function Overview() {
  const status = usePoll("/api/board/status");
  const list = usePoll("/api/board/list");
  const config = usePoll("/api/board/config", null);
  const model = useMemo(() => overview(status.data, list.data), [status.data, list.data]);
  const stale = status.stale || list.stale;
  const { dialog, notice, open, onEvent } = useBoardWrite(model.actuators);
  const [filter, setFilter] = useState<"claimed" | "all">("claimed");
  const shownActuators = filter === "claimed" ? model.actuators.filter((a) => a.source !== DASH) : model.actuators;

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

  const boardDraw = model.boardDraw === null ? null : Math.round(model.boardDraw);
  const budgetW = finiteNumber((configOf(config.data).doc as { budget_w?: unknown } | null)?.budget_w);
  const budget = budgetW === null ? null : Math.round(budgetW);
  const cpu = model.cpuPackageC === null ? null : Math.round(model.cpuPackageC);
  const hottest = model.hottestGpu;
  const soc = model.ecoflowBatteryPct === null ? null : Math.round(model.ecoflowBatteryPct);

  return (
    <Box>
      <Stack direction="row" spacing={1} sx={{ mb: 2, flexWrap: "wrap", alignItems: "center" }}>
        <Chip size="small" color="success" label={`running ${model.pluginsRunning}/${model.pluginsTotal}`} />
        {model.pluginsFaulted > 0 && <Chip size="small" color="error" label={`faulted ${model.pluginsFaulted}`} />}
        <Chip size="small" label={`budget ${model.budgetW ?? DASH} W ${model.budgetState}`} />
        <Chip size="small" label={`policy ${model.policy ? "on" : "off"}`} />
        <Chip size="small" label={`drift ${model.drift}`} />
        <Chip size="small" color={model.tripped ? "error" : "default"} label={model.tripped ?? "no trip"} />
        {stale && <Chip size="small" color="warning" label="stale" />}
        <Box sx={{ flex: 1 }} />
        <Typography variant="caption" color="text.secondary">{model.commit === null ? DASH : model.commit.slice(0, 7)} · {now} ET</Typography>
      </Stack>
      {notice && <Alert severity={notice === "Sent." ? "success" : "error"} sx={{ mb: 2 }}>{notice}</Alert>}

      <Stack direction="row" spacing={2} sx={{ mb: 2, flexWrap: "wrap" }}>
        <Stat
          label="Board draw"
          value={watts(model.boardDraw)}
          sub={`of ${budget === null ? DASH : `${budget} W`} budget`}
          gauge={boardDraw !== null && budget !== null && budget > 0 ? { value: boardDraw, max: budget } : null}
        />
        <Stat
          label="CPU package"
          value={celsius(model.cpuPackageC)}
          sub={`trip at ${DASH}`}
          gauge={cpu === null ? null : { value: cpu, max: 100 }}
        />
        <Stat
          label="Hottest GPU"
          value={celsius(hottest?.c ?? null)}
          sub={hottest === null ? DASH : hottest.name}
          gauge={hottest === null ? null : { value: Math.round(hottest.c), max: 100 }}
        />
        <Stat
          label="EcoFlow input"
          value={watts(model.ecoflowInputW)}
          sub={soc === null ? DASH : `battery ${soc}%`}
          gauge={soc === null ? null : { value: soc, max: 100 }}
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
                    <TableCell>{splitName(s.key)}</TableCell>
                    <TableCell align="right">{watts(s.limit)}</TableCell>
                    <TableCell align="right">{watts(s.draw)}</TableCell>
                    <TableCell>
                      {s.limit !== null && s.draw !== null && s.limit > 0 ? (
                        <LinearProgress variant="determinate" value={Math.min(100, (s.draw / s.limit) * 100)} />
                      ) : null}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            <Typography variant="caption" color="text.secondary">
              {`Sum ${whole(model.boardDraw)} W of ${whole(model.splitLimitSumW)} W`}
            </Typography>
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
          <Stack direction="row" spacing={1} sx={{ mb: 1, alignItems: "center" }}>
            <Typography variant="subtitle2">{`Actuators · filter ${filter}`}</Typography>
            <Box sx={{ flex: 1 }} />
            <ToggleButtonGroup
              size="small"
              exclusive
              value={filter}
              onChange={(_e, v: "claimed" | "all" | null) => {
                if (v) setFilter(v);
              }}
            >
              <ToggleButton value="claimed">claimed</ToggleButton>
              <ToggleButton value="all">all</ToggleButton>
            </ToggleButtonGroup>
          </Stack>
          <DataGrid<ActuatorRow>
            rows={shownActuators}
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
