"use client";

import { useMemo } from "react";
import { Alert, Box, Divider, Grid, Stack, Typography } from "@mui/material";
import { BarChart } from "@mui/x-charts/BarChart";
import { ChartsReferenceLine } from "@mui/x-charts/ChartsReferenceLine";
import { actuatorRows, splitName } from "@/lib/board-model";
import { BUDGET_GROUP, configOf, pageCurves, powerModel, wholeOrDash } from "@/lib/pages-model";
import { fmtInt, fmtPct, fmtRatio, fmtW } from "@/lib/format";
import { COLOR, DIVIDER, ENTITY, loadBand } from "@/lib/tokens";
import { ArcGauge } from "@/components/kit/ArcGauge";
import { PowerIcon } from "@/components/kit/icons";
import { GradientMeter } from "@/components/kit/GradientMeter";
import { StatePill } from "@/components/kit/chips";
import { TimeSeriesChart } from "@/components/kit/TimeSeriesChart";
import { SectionHeader } from "@/components/kit/SectionHeader";
import { Dim, EmptyState, StaleChip } from "@/components/kit/states";
import { useHistory } from "@/components/kit/useHistory";
import { usePoll } from "@/components/usePoll";
import { useBoardWrite } from "@/components/useBoardWrite";
import SetDialog from "@/components/SetDialog";
import CurveDialog from "@/components/CurveDialog";
import PageCurves from "@/components/PageCurves";
import WriteNotice from "@/components/WriteNotice";
import { ActuatorTable } from "./ActuatorTable";
import { Panel } from "./Panel";

const HISTORY_KEYS = ["nvml-gpu/blackwell_power_draw_w", "nvml-gpu/ada_power_draw_w", "cpu/rapl.package-0.power_w", "xe-b70-power/power_draw_w"];
/** The packet budget's four keys plus the B70 power cap: every key the Power page owns. */
const POWER_KEYS: readonly string[] = [...BUDGET_GROUP, "xe-b70-power/power_cap_w"];
const LIMIT_SERIES = [
  { key: "nvml-gpu/blackwell_power_limit_w", label: "Blackwell", color: ENTITY.blackwell },
  { key: "nvml-gpu/ada_power_limit_w", label: "Ada", color: ENTITY.ada },
  { key: "cpu-power/pl2_w", label: "CPU PL2", color: ENTITY.cpu },
];

export default function Power() {
  const status = usePoll("/api/board/status");
  const list = usePoll("/api/board/list");
  const config = usePoll("/api/board/config", null);
  const m = useMemo(
    () => powerModel(status.data, list.data, configOf(config.data).doc),
    [status.data, list.data, config.data],
  );
  const { rows: history } = useHistory(HISTORY_KEYS, 3600);
  const actuators = useMemo(() => actuatorRows(list.data, status.data), [list.data, status.data]);
  const { dialog, notice, setNotice, noticeOk, showNotice, open, onEvent, curveKey, openCurve, closeCurve, reloadConfig, curveLabel } = useBoardWrite(actuators, config.reload);
  // A saved curve changes the config the page shows and the one the Set dialog checks, so both reload.
  const reloadBoth = () => {
    config.reload();
    reloadConfig();
  };
  const budgetRows = POWER_KEYS.flatMap((k) => actuators.filter((a) => a.key === k));
  const { doc, expect } = configOf(config.data);
  const stale = status.stale || list.stale;
  const now = Math.floor(Date.now() / 1000);
  const budget = m.cap;
  const limitOf = (key: string) => m.rows.find((r) => r.key === key)?.limit ?? null;
  const allLimits = LIMIT_SERIES.every((s) => limitOf(s.key) !== null);
  const yMax = Math.max(budget ?? 0, m.limitSum ?? 0) * 1.05;
  const refLines = [
    ...(budget === null ? [] : [{ y: budget, label: `budget ${fmtW(budget)}`, color: COLOR.red }]),
    ...(m.limitSum === null ? [] : [{ y: m.limitSum, label: `limits ${fmtW(m.limitSum)}`, color: COLOR.amber }]),
  ];

  return (
    <Box>
      <SectionHeader variant="page" title="Power budget" icon={<PowerIcon />} action={<StaleChip show={stale} />} />
      <WriteNotice text={notice} ok={noticeOk} onClose={() => setNotice(null)} />
      <Dim when={stale}>
      <Grid container spacing={2} sx={{ mt: 0 }}>
        <Grid size={{ xs: 12, md: 4 }}>
          <Panel title="Board draw">
            <Stack sx={{ alignItems: "center" }}>
              <ArcGauge
                size={200} value={m.boardDraw === null ? null : Math.round(m.boardDraw)} max={budget ?? 0}
                gradient={budget && m.boardDraw !== null ? loadBand(m.boardDraw / budget).gradient : "power"}
                text={fmtW(m.boardDraw)} label="Board draw"
              />
              <Typography variant="caption" color="textSecondary">{`of ${fmtW(budget)} budget`}</Typography>
            </Stack>
            <Stack direction="row" spacing={1} sx={{ mt: 1, alignItems: "center" }}>
              <StatePill state={m.state} />
            </Stack>
            <Alert severity="info" icon={false} sx={{ mt: 1 }}>{m.reason}</Alert>
          </Panel>
        </Grid>
        <Grid size={{ xs: 12, md: 8 }}>
          <Panel title="Allocation" subtitle="limits that count against the budget">
            {allLimits ? (
              <>
                <BarChart
                  height={120} layout="horizontal" skipAnimation hideLegend
                  yAxis={[{ scaleType: "band", data: ["limits"], width: 0 }]}
                  xAxis={[{ min: 0, max: yMax, valueFormatter: (v: number) => fmtInt(v) }]}
                  series={LIMIT_SERIES.map((s) => ({ id: s.key, label: s.label, color: s.color, stack: "alloc", data: [limitOf(s.key)] }))}
                >
                  {budget !== null && (
                    <ChartsReferenceLine
                      x={budget} label={`budget ${fmtW(budget)}`}
                      lineStyle={{ stroke: COLOR.red, strokeDasharray: "6 4" }} labelStyle={{ fill: COLOR.red, fontSize: 11 }}
                    />
                  )}
                </BarChart>
                <Stack direction="row" spacing={2} sx={{ mt: 1, flexWrap: "wrap" }}>
                  {LIMIT_SERIES.map((s) => (
                    <Stack key={s.key} direction="row" spacing={0.75} sx={{ alignItems: "center" }}>
                      <Box sx={{ width: 10, height: 10, borderRadius: "50%", bgcolor: s.color }} />
                      <Typography variant="body2">{`${s.label} ${fmtW(limitOf(s.key))}`}</Typography>
                    </Stack>
                  ))}
                </Stack>
              </>
            ) : (
              <EmptyState text="a budget limit is missing" height={120} />
            )}
            <Typography variant="body2" sx={{ mt: 1 }}>{`Sum ${wholeOrDash(m.boardDraw)} W of ${wholeOrDash(m.limitSum)} W`}</Typography>
            <Typography variant="body2">
              {m.cap === null ? "no budget_w in the config entry" : `budget_w ${Math.round(m.cap)} W`}
            </Typography>
          </Panel>
        </Grid>
      </Grid>

      <Panel title="Split">
        <Grid container spacing={2}>
          {m.rows.map((r) => {
            const pct = r.draw !== null && r.limit !== null && r.limit > 0 ? fmtPct((r.draw / r.limit) * 100) : null;
            const note = r.key === "cpu-power/pl1_w" ? " · not in the sum" : "";
            return (
              <Grid key={r.key} size={{ xs: 12, md: 6 }}>
                <Box role="group" aria-label={splitName(r.key)}>
                  <GradientMeter label={splitName(r.key)} value={r.draw} max={r.limit} valueText={fmtRatio(r.draw, r.limit, " W")} />
                  {pct !== null && <Typography variant="caption" color="textSecondary">{`${pct} of limit${note}`}</Typography>}
                </Box>
              </Grid>
            );
          })}
          <Grid size={{ xs: 12, md: 6 }}>
            <Box role="group" aria-label="B70 · not in budget" sx={{ border: `1px dashed ${DIVIDER}`, borderRadius: "10px", p: 1.5 }}>
              <GradientMeter label="B70 · not in budget" value={m.b70.draw} max={m.b70.limit} valueText={fmtRatio(m.b70.draw, m.b70.limit, " W")} />
              <Divider sx={{ my: 1 }} />
              <Typography variant="caption" color="textSecondary">outside the budget sum</Typography>
            </Box>
          </Grid>
        </Grid>
      </Panel>

      <Panel title="Last hour">
        <TimeSeriesChart
          title="Draw W" unit=" W" stacked
          rows={history}
          series={[
            { key: "nvml-gpu/blackwell_power_draw_w", label: "Blackwell", color: ENTITY.blackwell },
            { key: "nvml-gpu/ada_power_draw_w", label: "Ada", color: ENTITY.ada },
            { key: "cpu/rapl.package-0.power_w", label: "CPU package", color: ENTITY.cpu },
          ]}
          startS={now - 3600} endS={now} yMin={0} yMax={yMax || undefined} refLines={refLines}
        />
      </Panel>
      <Panel title="Budget controls">
        <ActuatorTable rows={budgetRows} onOpen={open} onCurve={(r) => openCurve(r.key)} curveLabel={curveLabel} />
      </Panel>
      <PageCurves
        title="Power curves" rows={pageCurves(doc, status.data, (k) => POWER_KEYS.includes(k))} onEdit={openCurve}
      />
      </Dim>
      <SetDialog state={dialog} onEvent={onEvent} />
      <CurveDialog status={status.data}
        actuatorKey={curveKey} doc={doc} expect={expect} list={list.data} onClose={closeCurve}
        onResult={showNotice} reloadConfig={reloadBoth}
      />
    </Box>
  );
}
