"use client";

import { Fragment, useMemo, type ReactNode } from "react";
import { Accordion, AccordionDetails, AccordionSummary, Alert, Box, Button, Card, Chip, Stack, Typography } from "@mui/material";
import { LineChart } from "@mui/x-charts/LineChart";
import { DataGrid, type GridColDef } from "@mui/x-data-grid";
import { actuatorRows, asObject, DASH, text, type ActuatorRow } from "@/lib/board-model";
import { gpuViews, type GpuView } from "@/lib/gpu-model";
import { ownerOf, pageCurves } from "@/lib/pages-model";
import { fmtC, fmtGib, fmtMhz, fmtPct, fmtRatio, fmtRpm, fmtW } from "@/lib/format";
import { COLOR, ENTITY, MONO, TEXT, loadBand, tempBand } from "@/lib/tokens";
import { dataGridSx } from "@/components/theme";
import { ArcGauge } from "@/components/kit/ArcGauge";
import { FanGlyph } from "@/components/kit/FanGlyph";
import { GradientMeter } from "@/components/kit/GradientMeter";
import { DriverChip, SignedChip, StatePill, TempChip } from "@/components/kit/chips";
import { GpuIcon } from "@/components/kit/icons";
import { SectionHeader } from "@/components/kit/SectionHeader";
import { SparkCell } from "@/components/kit/SparkCell";
import { Dim, LoadingBlock, StaleChip } from "@/components/kit/states";
import { seriesOf, useHistory, type HistoryRow } from "@/components/kit/useHistory";
import { usePoll } from "@/components/usePoll";
import { useBoardWrite } from "@/components/useBoardWrite";
import SetDialog from "@/components/SetDialog";
import CurveDialog from "@/components/CurveDialog";
import PageCurves from "@/components/PageCurves";
import WriteNotice from "@/components/WriteNotice";
import type { DialogMode } from "@/lib/set-dialog";
import { ActuatorTable } from "./ActuatorTable";

type Open = (mode: DialogMode, row: ActuatorRow) => void;
type OpenCurve = (key: string) => void;
type CurveLabel = (key: string) => string;

const HISTORY: Record<GpuView["id"], { draw: string; temp: string }> = {
  blackwell: { draw: "nvml-gpu/blackwell_power_draw_w", temp: "nvml-fan/blackwell_temp" },
  ada: { draw: "nvml-gpu/ada_power_draw_w", temp: "nvml-fan/ada_temp" },
  b70: { draw: "xe-b70-power/power_draw_w", temp: "xe-b70/temp_pkg" },
};
const HISTORY_KEYS = [
  ...Object.values(HISTORY).flatMap((h) => [h.draw, h.temp]),
  "xe-b70-power/busy_pct",
  "xe-b70-power/gt_act_mhz",
];

/** One card row: an overline heading with its name, then the row's content. */
function Section({ name, children }: { name: string; children: ReactNode }) {
  return (
    <Stack spacing={1} sx={{ minWidth: 0 }}>
      <Typography variant="overline" component="div" data-testid="gpu-section">{name}</Typography>
      {children}
    </Stack>
  );
}

function GpuCard({ g, history, open, openCurve, curveLabel, ocState }: { g: GpuView; history: HistoryRow[]; open: Open; openCurve: OpenCurve; curveLabel: CurveLabel; ocState: string }) {
  const nvidia = g.id !== "b70";
  const { power, fan } = g;
  const keys = HISTORY[g.id];
  const temp = g.temps[0].c;
  const powerGradient = power.draw !== null && power.limit !== null && power.limit > 0
    ? loadBand(power.draw / power.limit).gradient
    : "power";
  const tempColor = temp === null ? COLOR.slate : tempBand(temp).color;
  const ocCount = g.oc.scalars.length + g.oc.vf.length;

  return (
    <Card
      role="group" aria-label={g.name}
      sx={{
        p: 2, position: "relative", overflow: "hidden", rowGap: 1.5,
        display: "grid", gridTemplateRows: "subgrid", gridRow: "span 8",
        "&::before": { content: '""', position: "absolute", top: 0, left: 0, right: 0, height: 3, background: `linear-gradient(90deg, ${g.color}, transparent)` },
      }}
    >
      <Stack direction="row" spacing={1} sx={{ alignItems: "center", flexWrap: "wrap", rowGap: 0.5 }}>
        <Typography variant="h6">{g.name}</Typography>
        <Box sx={{ flex: 1 }} />
        {g.temps.map((t) => <TempChip key={t.label} c={t.c} label={t.label} />)}
        {g.differ !== null && <StatePill state={g.differ} />}
        {g.statesCovered !== null && <Chip size="small" label={`states ${g.statesCovered}/2`} />}
      </Stack>

      <Section name="Gauges">
        <Stack direction="row" sx={{ justifyContent: "space-around", flexWrap: "wrap", gap: 2 }}>
          <Stack sx={{ alignItems: "center" }}>
            <ArcGauge
              size={128} value={power.draw === null ? null : Math.round(power.draw)} max={power.limit ?? 0}
              gradient={powerGradient} text={fmtW(power.draw)} label={`${g.name} power`}
            />
            <Typography variant="caption" color="textSecondary">
              {power.draw === null
                ? `${power.limitLabel} ${fmtW(power.limit)} · draw not published`
                : `of ${fmtW(power.limit)} ${power.limitLabel}`}
            </Typography>
          </Stack>
          <Stack sx={{ alignItems: "center" }}>
            <ArcGauge
              size={128} value={temp === null ? null : Math.round(temp)} max={100}
              gradient="heat" text={fmtC(temp)} label={`${g.name} temperature`}
            />
            <Typography variant="caption" color="textSecondary">{g.temps[0].label}</Typography>
          </Stack>
        </Stack>
      </Section>

      <Section name="Clocks">
        <GradientMeter
          label={g.clock.label} value={g.clock.mhz} max={g.clock.maxMhz}
          valueText={fmtRatio(g.clock.mhz, g.clock.maxMhz, " MHz")} gradient="power" markers={g.clock.markers}
        />
        <GradientMeter label="mem clock" value={g.memClockMhz} max={null} valueText={fmtMhz(g.memClockMhz)} />
        <GradientMeter label="VRAM" value={g.vram.usedGib} max={g.vram.totalGib} valueText={fmtGib(g.vram.usedGib, g.vram.totalGib)} />
        <GradientMeter
          label="utilization" value={g.utilPct} max={100}
          valueText={nvidia ? fmtPct(g.utilPct) : `${fmtPct(g.utilPct)} · ${g.utilNote}`}
        />
      </Section>

      <Section name="Fan">
        <GradientMeter
          label="fan" value={fan.speedPct} max={100} gradient="fan"
          valueText={fan.hasRpm && fan.rpm !== null ? `${fmtRpm(fan.rpm)} · ${fmtPct(fan.speedPct)}` : fmtPct(fan.speedPct)}
          markers={fan.floorPct === null ? [] : [{ at: fan.floorPct, label: `floor ${fan.floorPct}%`, color: COLOR.amber }]}
        />
        <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
          <FanGlyph speedPct={fan.speedPct} stopped={fan.hasRpm && fan.rpm === 0} color={fan.color} size={18} />
          <DriverChip driver={fan.driver} />
        </Stack>
      </Section>

      <Section name="Offsets">
        {g.offsets.length === 0 ? (
          <Typography variant="body2" color="textSecondary">{DASH}</Typography>
        ) : (
          <Stack direction="row" sx={{ flexWrap: "wrap", gap: 1 }}>
            {g.offsets.map((o) => <SignedChip key={o.label} label={o.label} value={o.value} unit={o.unit} />)}
          </Stack>
        )}
      </Section>

      <Section name="History">
        <Stack direction="row" spacing={2}>
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography variant="caption" color="textSecondary">power draw</Typography>
            <SparkCell data={seriesOf(history, keys.draw)} color={g.color} height={36} min={0} label={`${g.name} power history`} />
          </Box>
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography variant="caption" color="textSecondary">temperature</Typography>
            <SparkCell data={seriesOf(history, keys.temp)} color={tempColor} height={36} label={`${g.name} temperature history`} />
          </Box>
        </Stack>
      </Section>

      <Section name="Limits">
        <ActuatorTable rows={g.actuators} onOpen={open} onCurve={(r) => openCurve(r.key)} curveLabel={curveLabel} compact />
      </Section>

      {nvidia ? (
        <Section name="VBIOS">
          {g.vbios.length === 0 ? (
            <Typography variant="body2" color="textSecondary">{DASH}</Typography>
          ) : (
            <Box component="dl" sx={{ display: "grid", gridTemplateColumns: "auto 1fr", columnGap: 2, rowGap: 0.5, m: 0 }}>
              {g.vbios.map((r) => (
                <Fragment key={r.key}>
                  <Box component="dt" sx={{ fontFamily: MONO, color: TEXT.secondary, fontSize: 12 }}>{r.key}</Box>
                  <Box component="dd" sx={{ m: 0, fontWeight: 600, fontSize: 12 }}>{r.value}</Box>
                </Fragment>
              ))}
            </Box>
          )}
        </Section>
      ) : (
        <Section name="Overclock">
          {ocCount > 0 ? (
            <OcAccordion g={g} ocState={ocState} open={open} openCurve={openCurve} curveLabel={curveLabel} />
          ) : (
            <Typography variant="body2" color="textSecondary">{DASH}</Typography>
          )}
        </Section>
      )}
    </Card>
  );
}

function OcAccordion({ g, ocState, open, openCurve, curveLabel }: { g: GpuView; ocState: string; open: Open; openCurve: OpenCurve; curveLabel: CurveLabel }) {
  const all = [...g.oc.scalars, ...g.oc.vf];
  const published = all.some((r) => r.value !== null);
  const cols: GridColDef<ActuatorRow>[] = [
    { field: "key", headerName: "Key", flex: 1.4, minWidth: 180 },
    { field: "now", headerName: "Now", width: 90 },
    { field: "target", headerName: "Target", width: 90 },
    { field: "range", headerName: "Range", flex: 1, minWidth: 120 },
    { field: "source", headerName: "Source", width: 120 },
    {
      field: "set", headerName: "Set", width: 90, sortable: false,
      renderCell: ({ row }) => <Button size="small" variant="outlined" onClick={() => open("set", row)}>Set</Button>,
    },
    {
      field: "clear", headerName: "Clear", width: 90, sortable: false,
      renderCell: ({ row }) => <Button size="small" variant="text" color="inherit" onClick={() => open("clear", row)}>Clear</Button>,
    },
    {
      field: "curve", headerName: "Curve", width: 90, sortable: false,
      renderCell: ({ row }) => <Button size="small" variant="text" color="inherit" onClick={() => openCurve(row.key)}>{curveLabel(row.key)}</Button>,
    },
  ];
  const applied = g.ocAppliedMhz === null ? `applied VRAM ${DASH}` : `applied VRAM ${g.ocAppliedMhz} MHz`;
  return (
    <Accordion slotProps={{ transition: { unmountOnExit: true } }}>
      <AccordionSummary expandIcon={<span aria-hidden>▾</span>}>
        <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
          <Typography variant="subtitle2">{`${applied} · ${all.length} keys`}</Typography>
          <StatePill state={ocState} />
        </Stack>
      </AccordionSummary>
      <AccordionDetails>
        {!published && (
          <Alert severity="info" sx={{ mb: 1 }}>No values are published. The xe-b70-oc plugin is off.</Alert>
        )}
        <ActuatorTable rows={g.oc.scalars} onOpen={open} onCurve={(r) => openCurve(r.key)} curveLabel={curveLabel} compact />
        {g.oc.vf.some((r) => r.value !== null) && (
          <LineChart
            height={200} skipAnimation hideLegend
            xAxis={[{ scaleType: "linear", data: g.oc.vf.map((_, i) => i) }]}
            series={[{ label: "vf mV", data: g.oc.vf.map((r) => r.value), color: ENTITY.b70, area: true, showMark: true }]}
          />
        )}
        <DataGrid
          rows={g.oc.vf} columns={cols} density="compact" autoHeight sx={dataGridSx}
          initialState={{ pagination: { paginationModel: { pageSize: 20 } } }}
          pageSizeOptions={[20, 86]} disableRowSelectionOnClick
        />
      </AccordionDetails>
    </Accordion>
  );
}

export default function Gpus() {
  const status = usePoll("/api/board/status");
  const list = usePoll("/api/board/list");
  const rows = useMemo(() => actuatorRows(list.data, status.data), [list.data, status.data]);
  // The hook's config is the page's only config read, so the Set dialog and the curve dialog see one doc.
  const { dialog, notice, setNotice, noticeOk, showNotice, open, onEvent, curveKey, openCurve, closeCurve, doc, expect, reloadConfig, curveLabel } = useBoardWrite(rows);
  const views = useMemo(() => gpuViews(list.data, status.data), [list.data, status.data]);
  const { rows: history } = useHistory(HISTORY_KEYS, 900);
  const stale = status.stale || list.stale;
  const waiting = list.data === null && !list.stale;
  const ocState = text(asObject(asObject(asObject(status.data).plugins)["xe-b70-oc"]).state) ?? DASH;

  return (
    <Box>
      <SectionHeader variant="page" title="GPUs" icon={<GpuIcon />} action={<StaleChip show={stale} />} />
      <WriteNotice text={notice} ok={noticeOk} onClose={() => setNotice(null)} />
      <Dim when={stale}>
        <Box sx={{ display: "grid", gap: 2, gridTemplateColumns: { xs: "minmax(0, 1fr)", lg: "repeat(3, minmax(0, 1fr))" } }}>
          {views.map((g) => (
            waiting
              ? <LoadingBlock key={g.id} height={220} />
              : <GpuCard key={g.id} g={g} history={history} open={open} openCurve={openCurve} curveLabel={curveLabel} ocState={ocState} />
          ))}
        </Box>
        <PageCurves title="GPU curves" rows={pageCurves(doc, status.data, (k) => ownerOf(k) === "gpus")} onEdit={openCurve} />
      </Dim>
      <SetDialog state={dialog} onEvent={onEvent} />
      <CurveDialog status={status.data}
        actuatorKey={curveKey} doc={doc} expect={expect} list={list.data} onClose={closeCurve}
        onResult={showNotice} reloadConfig={reloadConfig}
      />
    </Box>
  );
}
