"use client";

import { useMemo, useState } from "react";
import Link from "next/link";
import { Box, Button, Chip, Divider, Grid, Stack, ToggleButton, ToggleButtonGroup, Typography } from "@mui/material";
import { DataGrid, type GridColDef } from "@mui/x-data-grid";
import { asObject, CPU_PACKAGE_TEMP, DASH, finiteNumber, overview, splitName, type ActuatorRow } from "@/lib/board-model";
import { configOf, wholeOrDash } from "@/lib/pages-model";
import { cpuView, loadCaption } from "@/lib/cpu-model";
import { fanViews } from "@/lib/fan-model";
import { vramGib } from "@/lib/gpu-model";
import { fmtC, fmtGib, fmtMhz, fmtPct, fmtRatio, fmtW } from "@/lib/format";
import { COLOR, ENTITY, MONO, loadBand, tempBand } from "@/lib/tokens";
import { dataGridSx } from "@/components/theme";
import { StatePill, TempChip } from "@/components/kit/chips";
import { FanTile } from "@/components/kit/FanTile";
import { GradientMeter } from "@/components/kit/GradientMeter";
import { SparkCell } from "@/components/kit/SparkCell";
import { StatCard } from "@/components/kit/StatCard";
import { useHistory, seriesOf, sumSeries } from "@/components/kit/useHistory";
import { FanIcon, GpuIcon, OverviewIcon, PowerIcon, ThermoIcon } from "@/components/kit/icons";
import { SectionHeader } from "@/components/kit/SectionHeader";
import { StaleChip } from "@/components/kit/states";
import SetDialog from "./SetDialog";
import CurveDialog from "./CurveDialog";
import WriteNotice from "./WriteNotice";
import { Panel } from "./views/Panel";
import { usePoll } from "./usePoll";
import { useBoardWrite } from "./useBoardWrite";

const HISTORY_KEYS = [
  "nvml-gpu/blackwell_power_draw_w", "nvml-gpu/ada_power_draw_w", "cpu/rapl.package-0.power_w", CPU_PACKAGE_TEMP, "cpu/util.total_pct", "cpu/mem.used_pct",
  "nvml-fan/blackwell_temp", "nvml-fan/ada_temp", "xe-b70/temp_pkg", "hwmon-ro/nvme.nvme0.temp1", "ec/temp_board2", "ecoflow/soc_percent",
];
const BOARD_DRAW_KEYS = ["nvml-gpu/blackwell_power_draw_w", "nvml-gpu/ada_power_draw_w", "cpu/rapl.package-0.power_w"];

const THERMALS = [
  { label: "CPU pkg", key: CPU_PACKAGE_TEMP },
  { label: "Blackwell", key: "nvml-fan/blackwell_temp" },
  { label: "Ada", key: "nvml-fan/ada_temp" },
  { label: "B70", key: "xe-b70/temp_pkg" },
  { label: "NVMe0", key: "hwmon-ro/nvme.nvme0.temp1" },
  { label: "EC sys2", key: "ec/temp_board2" },
];

// The GPU blocks read the same keys as the GPUs page's model. Each card's fan comes from fanViews.
const GPUS = [
  { name: "Blackwell", color: ENTITY.blackwell, temp: "nvml-fan/blackwell_temp", draw: "nvml-gpu/blackwell_power_draw_w", limit: "nvml-gpu/blackwell_power_limit_w", clock: "nvml-gpu/blackwell_gfx_clock_mhz", clockMax: "nvml-gpu/blackwell_locked_gfx_max_mhz", vramUsed: "nvml-gpu/blackwell_vram_used_mib", vramTotal: "nvml-gpu/blackwell_vram_total_mib" },
  { name: "Ada", color: ENTITY.ada, temp: "nvml-fan/ada_temp", draw: "nvml-gpu/ada_power_draw_w", limit: "nvml-gpu/ada_power_limit_w", clock: "nvml-gpu/ada_gfx_clock_mhz", clockMax: "nvml-gpu/ada_locked_gfx_max_mhz", vramUsed: "nvml-gpu/ada_vram_used_mib", vramTotal: "nvml-gpu/ada_vram_total_mib" },
  { name: "B70", color: ENTITY.b70, temp: "xe-b70/temp_pkg", draw: "xe-b70-power/power_draw_w", limit: "xe-b70-power/power_cap_w", clock: "xe-b70-power/gt_act_mhz", clockMax: "xe-b70-power/gt_max_mhz", vramUsed: "xe-b70/vram_used_mib", vramTotal: "xe-b70/vram_total_mib" },
];

export default function Overview() {
  const status = usePoll("/api/board/status");
  const list = usePoll("/api/board/list");
  const config = usePoll("/api/board/config", null);
  const model = useMemo(() => overview(status.data, list.data), [status.data, list.data]);
  const fans = useMemo(() => fanViews(list.data, status.data), [list.data, status.data]);
  const cpu = useMemo(() => cpuView(list.data, status.data), [list.data, status.data]);
  const { rows } = useHistory(HISTORY_KEYS, 900);
  const { dialog, notice, setNotice, noticeOk, showNotice, open, onEvent, curveKey, openCurve, closeCurve, doc, expect, reloadConfig, curveLabel } = useBoardWrite(model.actuators);
  const [filter, setFilter] = useState<"claimed" | "all">("claimed");
  // Claimed is the TUI's default list: the keys the status requests.
  const requested = new Set(Object.keys(asObject(asObject(status.data).requests)));
  const shownActuators = filter === "claimed" ? model.actuators.filter((a) => requested.has(a.key)) : model.actuators;
  const stale = list.stale; // a failed status poll shows its stale chip in the Frame
  const readings = asObject(asObject(list.data).readings);

  const columns: GridColDef<ActuatorRow>[] = [
    { field: "key", headerName: "Key", flex: 1.4, renderCell: (p) => <Box component="span" sx={{ fontFamily: MONO }}>{p.value}</Box> },
    { field: "now", headerName: "Now", flex: 0.6 },
    { field: "target", headerName: "Target", flex: 0.6 },
    { field: "stock", headerName: "Stock", flex: 0.6 },
    { field: "range", headerName: "Range", flex: 0.9 },
    { field: "source", headerName: "Source", flex: 0.9, renderCell: (p) => (p.value === DASH ? DASH : <StatePill state={p.value} />) },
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
    {
      field: "curve",
      headerName: "Curve",
      sortable: false,
      filterable: false,
      renderCell: (p) => <Button size="small" onClick={() => openCurve(p.row.key)}>{curveLabel(p.row.key)}</Button>,
    },
  ];

  const budget = finiteNumber(asObject(configOf(config.data).doc).budget_w) ?? model.budgetW;
  const boardDraw = model.boardDraw;
  const load = boardDraw !== null && budget !== null && budget > 0 ? { value: Math.round(boardDraw), max: budget, gradient: loadBand(boardDraw / budget).gradient } : null;
  const cpuC = model.cpuPackageC;
  const coreTemps = Object.keys(readings)
    .filter((k) => k.startsWith("hwmon-ro/coretemp.coretemp.0.temp"))
    .map((k) => finiteNumber(readings[k]))
    .filter((n): n is number => n !== null);
  const hottestCore = coreTemps.length === 0 ? null : Math.max(...coreTemps);
  const hottest = model.hottestGpu;
  const hottestCard = GPUS.find((g) => g.name === hottest?.name);
  const soc = model.ecoflowBatteryPct;
  const splitSum = model.splitLimitSumW;

  return (
    <Box>
      <SectionHeader variant="page" title="Overview" icon={<OverviewIcon />} action={<StaleChip show={stale} />} />
      <WriteNotice text={notice} ok={noticeOk} onClose={() => setNotice(null)} />

      <Grid container spacing={2} sx={{ mb: 2 }}>
        <Grid size={{ xs: 12, sm: 6, lg: 4, xl: 2 }}>
          <StatCard
            label="Board draw" value={fmtW(boardDraw)} caption={`of ${budget === null ? DASH : fmtW(budget)} budget`}
            accent={COLOR.cyan} gauge={load} spark={sumSeries(rows, BOARD_DRAW_KEYS)}
          />
        </Grid>
        <Grid size={{ xs: 12, sm: 6, lg: 4, xl: 2 }}>
          <StatCard
            label="CPU package" value={fmtC(cpuC)} caption={hottestCore === null ? "package sensor" : `hottest core ${fmtC(hottestCore)}`}
            accent={cpuC === null ? COLOR.cyan : tempBand(cpuC).color}
            gauge={cpuC === null ? null : { value: Math.round(cpuC), max: 100, gradient: "heat" }} spark={seriesOf(rows, CPU_PACKAGE_TEMP)}
          />
        </Grid>
        <Grid size={{ xs: 12, sm: 6, lg: 4, xl: 2 }}>
          <StatCard
            label="CPU load" value={fmtPct(cpu.utilPct)} caption={loadCaption(cpu)} accent={ENTITY.cpu}
            gauge={cpu.utilPct === null ? null : { value: Math.round(cpu.utilPct), max: 100, gradient: loadBand(cpu.utilPct / 100).gradient }}
            spark={seriesOf(rows, "cpu/util.total_pct")}
          />
        </Grid>
        <Grid size={{ xs: 12, sm: 6, lg: 4, xl: 2 }}>
          <StatCard
            label="Memory" value={fmtPct(cpu.memory.usedPct)} caption={fmtGib(cpu.memory.usedGib, cpu.memory.totalGib)}
            accent={ENTITY.cpu}
            gauge={cpu.memory.usedPct === null ? null : { value: Math.round(cpu.memory.usedPct), max: 100, gradient: loadBand(cpu.memory.usedPct / 100).gradient }}
            spark={seriesOf(rows, "cpu/mem.used_pct")}
          />
        </Grid>
        <Grid size={{ xs: 12, sm: 6, lg: 4, xl: 2 }}>
          <StatCard
            label="Hottest GPU" value={fmtC(hottest?.c ?? null)} caption={hottest?.name ?? DASH}
            accent={hottestCard?.color ?? COLOR.cyan}
            gauge={hottest === null ? null : { value: Math.round(hottest.c), max: 100, gradient: "heat" }}
            spark={hottestCard ? seriesOf(rows, hottestCard.temp) : undefined}
          />
        </Grid>
        <Grid size={{ xs: 12, sm: 6, lg: 4, xl: 2 }}>
          <StatCard
            label="EcoFlow" value={fmtPct(soc)} caption={`input ${fmtW(model.ecoflowInputW)}`}
            accent={ENTITY.ecoflow}
            gauge={soc === null ? null : { value: Math.round(soc), max: 100, gradient: "battery" }} spark={seriesOf(rows, "ecoflow/soc_percent")}
          />
        </Grid>
      </Grid>

      <Grid container spacing={2} sx={{ mb: 2 }}>
        <Grid size={{ xs: 12, lg: 6 }}>
          <Panel title="Power budget split" icon={<PowerIcon />}>
            {model.splits.map((s) => (
              <Box key={s.key} sx={{ mb: 1.5 }}>
                <GradientMeter label={splitName(s.key)} value={s.draw} max={s.limit} valueText={fmtRatio(s.draw, s.limit, " W")} />
              </Box>
            ))}
            <Divider sx={{ my: 1 }} />
            <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
              <Typography variant="body2" sx={{ flex: 1 }}>{`Sum ${wholeOrDash(boardDraw)} W of ${wholeOrDash(splitSum)} W`}</Typography>
              {budget !== null && splitSum !== null && (
                budget - splitSum < 0
                  ? <Chip size="small" color="error" label={`over by ${fmtW(splitSum - budget)}`} />
                  : <Chip size="small" label={`budget ${fmtW(budget)} · ${fmtW(budget - splitSum)} unallocated`} />
              )}
            </Stack>
          </Panel>
        </Grid>
        <Grid size={{ xs: 12, lg: 6 }}>
          <Panel title="Thermals" icon={<ThermoIcon />}>
            <Grid container spacing={1}>
              {THERMALS.map((t) => {
                const value = finiteNumber(readings[t.key]);
                return (
                  <Grid key={t.key} size={{ xs: 12, sm: 6 }}>
                    <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
                      <Typography variant="body2" sx={{ width: 84 }}>{t.label}</Typography>
                      <TempChip c={value} />
                      <Box sx={{ flex: 1, minWidth: 0 }}>
                        <SparkCell
                          data={seriesOf(rows, t.key)} height={28} min={20} max={100} label={`${t.label} history`}
                          color={value === null ? COLOR.slate : tempBand(value).color}
                        />
                      </Box>
                    </Stack>
                  </Grid>
                );
              })}
            </Grid>
          </Panel>
        </Grid>
      </Grid>

      <Grid container spacing={2} sx={{ mb: 2 }}>
        <Grid size={{ xs: 12, lg: 7 }}>
          <Panel
            title="Fans" icon={<FanIcon />}
            action={<Button size="small" component={Link} href="/fans">Curves</Button>}
          >
            {fans.map((f) => <FanTile key={f.id} fan={f} dense />)}
          </Panel>
        </Grid>
        <Grid size={{ xs: 12, lg: 5 }}>
          <Panel title="GPUs" icon={<GpuIcon />}>
            {GPUS.map((g) => {
              const draw = finiteNumber(readings[g.draw]);
              const limit = finiteNumber(readings[g.limit]);
              const clock = finiteNumber(readings[g.clock]);
              const clockMax = finiteNumber(readings[g.clockMax]);
              const fanPct = fans.find((f) => f.name === g.name)?.speedPct ?? null;
              const vram = vramGib(readings, g.vramUsed, g.vramTotal);
              return (
                <Box key={g.name} sx={{ mb: 2 }}>
                  <Stack direction="row" spacing={1} sx={{ alignItems: "center", mb: 0.5 }}>
                    <Box sx={{ width: 10, height: 10, borderRadius: "50%", bgcolor: g.color }} />
                    <Typography variant="subtitle2">{g.name}</Typography>
                    <TempChip c={finiteNumber(readings[g.temp])} />
                    <Chip size="small" label={`fan ${fmtPct(fanPct)}`} />
                  </Stack>
                  <GradientMeter dense label="power" value={draw} max={limit} valueText={fmtRatio(draw, limit, " W")} />
                  <Box sx={{ mt: 0.5 }}>
                    <GradientMeter dense label="clock" value={clock} max={clockMax} valueText={fmtMhz(clock)} />
                  </Box>
                  <Box sx={{ mt: 0.5 }}>
                    <GradientMeter dense label="VRAM" value={vram.usedGib} max={vram.totalGib} valueText={fmtGib(vram.usedGib, vram.totalGib)} />
                  </Box>
                </Box>
              );
            })}
          </Panel>
        </Grid>
      </Grid>

      <Panel
        title={`Actuators · filter ${filter}`}
        action={
          <ToggleButtonGroup
            size="small" exclusive value={filter}
            onChange={(_e, v: "claimed" | "all" | null) => {
              if (v) setFilter(v);
            }}
          >
            <ToggleButton value="claimed">claimed</ToggleButton>
            <ToggleButton value="all">all</ToggleButton>
          </ToggleButtonGroup>
        }
      >
        <DataGrid<ActuatorRow>
          rows={shownActuators}
          columns={columns}
          hideFooter
          disableRowSelectionOnClick
          autoHeight
          density="compact"
          sx={dataGridSx}
        />
      </Panel>

      <SetDialog state={dialog} onEvent={onEvent} />
      <CurveDialog status={status.data}
        actuatorKey={curveKey} doc={doc} expect={expect} list={list.data} onClose={closeCurve}
        onResult={showNotice} reloadConfig={reloadConfig}
      />
    </Box>
  );
}
