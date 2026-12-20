"use client";

import { useMemo } from "react";
import { Accordion, AccordionDetails, AccordionSummary, Box, Grid, Stack, Typography } from "@mui/material";
import { BarChart } from "@mui/x-charts/BarChart";
import { actuatorRows, CPU_PACKAGE_TEMP, type ActuatorRow } from "@/lib/board-model";
import { cpuView, loadCaption } from "@/lib/cpu-model";
import { ownerOf, pageCurves } from "@/lib/pages-model";
import { fmtC, fmtGib, fmtInt, fmtMhz, fmtPct, fmtRatio, fmtW } from "@/lib/format";
import { COLOR, ENTITY, loadBand, tempBand, tint } from "@/lib/tokens";
import { ActuatorTable } from "./ActuatorTable";
import { Panel } from "./Panel";
import { StatCard } from "@/components/kit/StatCard";
import { TempChip } from "@/components/kit/chips";
import { GradientMeter } from "@/components/kit/GradientMeter";
import { SectionHeader } from "@/components/kit/SectionHeader";
import { CpuIcon } from "@/components/kit/icons";
import { Dim, EmptyState, LoadingBlock, StaleChip } from "@/components/kit/states";
import { seriesOf, useHistory } from "@/components/kit/useHistory";
import { usePoll } from "@/components/usePoll";
import { useBoardWrite } from "@/components/useBoardWrite";
import SetDialog from "@/components/SetDialog";
import CurveDialog from "@/components/CurveDialog";
import PageCurves from "@/components/PageCurves";
import WriteNotice from "@/components/WriteNotice";

const HISTORY_KEYS = [CPU_PACKAGE_TEMP, "cpu/rapl.package-0.power_w", "cpu/util.total_pct", "cpu/mem.used_pct"];
const IDLE_MHZ = 800;
const FREQ_PREFIX = "cpu-freq/";
const FREQ_GLOBAL = ["max_perf_pct", "min_perf_pct", "no_turbo", "hwp_dynamic_boost"];
const FREQ_PATTERNS = ["policy<N>_max_mhz", "policy<N>_min_mhz", "policy<N>_governor", "policy<N>_epp", "policy<N>_epp_raw"];

/** The per-policy keys matching one pattern, in policy-number order. */
function policyKeys(rows: ActuatorRow[], pattern: string): ActuatorRow[] {
  const suffix = pattern.replace("policy<N>_", "");
  const re = new RegExp(`^${FREQ_PREFIX}policy(\\d+)_${suffix}$`);
  return rows
    .map((r) => ({ r, m: re.exec(r.key) }))
    .filter((x): x is { r: ActuatorRow; m: RegExpExecArray } => x.m !== null)
    .sort((a, b) => Number(a.m[1]) - Number(b.m[1]))
    .map((x) => x.r);
}
const BANDS = [
  { label: "< 45", color: tempBand(40).color },
  { label: "45–59", color: tempBand(50).color },
  { label: "60–74", color: tempBand(65).color },
  { label: "75–84", color: tempBand(80).color },
  { label: "≥ 85", color: tempBand(90).color },
];

export default function Cpu() {
  const status = usePoll("/api/board/status");
  const list = usePoll("/api/board/list");
  const rows = useMemo(() => actuatorRows(list.data, status.data), [list.data, status.data]);
  const { dialog, notice, setNotice, noticeOk, showNotice, open, onEvent, curveKey, openCurve, closeCurve, doc, expect, reloadConfig, curveLabel } = useBoardWrite(rows);
  const freqRows = useMemo(() => rows.filter((r) => r.key.startsWith(FREQ_PREFIX)), [rows]);
  const globalFreq = FREQ_GLOBAL.map((g) => freqRows.find((r) => r.key === `${FREQ_PREFIX}${g}`)).filter((r): r is ActuatorRow => r !== undefined);
  const c = useMemo(() => cpuView(list.data, status.data), [list.data, status.data]);
  const { rows: history } = useHistory(HISTORY_KEYS, 900);
  const stale = status.stale || list.stale;
  const waiting = list.data === null && !list.stale;
  const busyCores = c.freq.filter((f) => f.mhz > IDLE_MHZ).length;
  const freqCeiling = Math.max(0, ...c.freq.map((f) => f.maxMhz ?? 0));
  const powerGauge = c.pl2 === null || c.pl2 <= 0 ? null : {
    value: c.packageW === null ? null : Math.round(c.packageW), max: c.pl2,
    gradient: loadBand((c.packageW ?? 0) / c.pl2).gradient,
  };

  return (
    <Box>
      <SectionHeader variant="page" title="CPU" icon={<CpuIcon />} action={<StaleChip show={stale} />} />
      <WriteNotice text={notice} ok={noticeOk} onClose={() => setNotice(null)} />
      <Dim when={stale}>
        <Grid container spacing={2} sx={{ mb: 2 }}>
          <Grid size={{ xs: 12, sm: 6, lg: 4, xl: 2 }}>
            {waiting ? <LoadingBlock height={150} /> : (
              <StatCard
                label="CPU load" value={fmtPct(c.utilPct)}
                caption={loadCaption(c)} accent={ENTITY.cpu}
                gauge={c.utilPct === null ? null : { value: Math.round(c.utilPct), max: 100, gradient: loadBand(c.utilPct / 100).gradient }}
                spark={seriesOf(history, "cpu/util.total_pct")}
              />
            )}
          </Grid>
          <Grid size={{ xs: 12, sm: 6, lg: 4, xl: 2 }}>
            {waiting ? <LoadingBlock height={150} /> : (
              <StatCard
                label="Memory" value={fmtPct(c.memory.usedPct)} caption={fmtGib(c.memory.usedGib, c.memory.totalGib)} accent={ENTITY.cpu}
                gauge={c.memory.usedPct === null ? null : { value: Math.round(c.memory.usedPct), max: 100, gradient: loadBand(c.memory.usedPct / 100).gradient }}
                spark={seriesOf(history, "cpu/mem.used_pct")}
              />
            )}
          </Grid>
          <Grid size={{ xs: 12, sm: 6, lg: 4, xl: 2 }}>
            {waiting ? <LoadingBlock height={150} /> : (
              <StatCard
                label="Package temperature" value={fmtC(c.packageC)}
                caption={`hottest core ${fmtC(c.hottestCoreC)} · no trip point published`} accent={ENTITY.cpu}
                gauge={{ value: c.packageC, max: 100, gradient: "heat" }}
                spark={seriesOf(history, CPU_PACKAGE_TEMP)}
              />
            )}
          </Grid>
          <Grid size={{ xs: 12, sm: 6, lg: 4, xl: 2 }}>
            {waiting ? <LoadingBlock height={150} /> : (
              <StatCard
                label="Package power" value={fmtW(c.packageW)}
                caption={`PL1 ${fmtW(c.pl1)} · PL2 ${fmtW(c.pl2)}`} accent={ENTITY.cpu}
                gauge={powerGauge} spark={seriesOf(history, "cpu/rapl.package-0.power_w")}
              />
            )}
          </Grid>
          <Grid size={{ xs: 12, sm: 6, lg: 4, xl: 2 }}>
            {waiting ? <LoadingBlock height={150} /> : (
              <StatCard
                label="Peak frequency" value={fmtMhz(c.freqMaxMhz)}
                caption={`${busyCores} of ${c.freq.length} cores above idle`} accent={COLOR.violet}
              />
            )}
          </Grid>
          <Grid size={{ xs: 12, sm: 6, lg: 4, xl: 2 }}>
            {waiting ? <LoadingBlock height={150} /> : (
              <StatCard
                label="Throttle events" value={fmtInt(c.throttle.pkg)}
                caption={`package · ${fmtInt(c.throttle.core)} core`} accent={COLOR.amber}
              />
            )}
          </Grid>
        </Grid>

        <Grid container spacing={2}>
          <Grid size={12}>
            {waiting ? <LoadingBlock height={220} /> : (
              <Panel title="Per-CPU load" subtitle="% busy">
                {c.coreUtil.length === 0 ? (
                  <EmptyState text="No per-CPU load reported" />
                ) : (
                  <Box sx={{ display: "grid", gridTemplateColumns: { xs: "repeat(2, 1fr)", md: "repeat(4, 1fr)" }, gap: 1.5 }}>
                    {c.coreUtil.map((u) => (
                      <GradientMeter key={u.cpu} dense label={`CPU ${u.cpu}`} value={u.pct} max={100} valueText={`${Math.round(u.pct)}%`} />
                    ))}
                  </Box>
                )}
              </Panel>
            )}
          </Grid>
          <Grid size={{ xs: 12, lg: 7 }}>
            {waiting ? <LoadingBlock height={220} /> : (
              <Panel title="Frequency by core" subtitle="MHz">
                {c.freq.length === 0 ? (
                  <EmptyState text="no frequency readings" />
                ) : (
                  <BarChart
                    height={240} skipAnimation hideLegend grid={{ horizontal: true }}
                    xAxis={[{ scaleType: "band", data: c.freq.map((f) => String(f.policy)) }]}
                    yAxis={[{
                      min: 0, max: freqCeiling > 0 ? freqCeiling : undefined, valueFormatter: (v: number) => fmtInt(v),
                      colorMap: { type: "piecewise", thresholds: [1000, 3000, 4500], colors: [COLOR.idle, COLOR.blue, COLOR.cyan, COLOR.violet] },
                    }]}
                    series={[{ label: "MHz", data: c.freq.map((f) => Math.round(f.mhz)) }]}
                  />
                )}
              </Panel>
            )}
          </Grid>
          <Grid size={{ xs: 12, lg: 5 }}>
            {waiting ? <LoadingBlock height={220} /> : (
              <Panel title="Core temperatures" subtitle="°C">
                {c.cores.length === 0 ? (
                  <EmptyState text="no core temperatures" />
                ) : (
                  <>
                    <Box sx={{ display: "grid", gridTemplateColumns: "repeat(8, 1fr)", gap: 0.75 }}>
                      {c.cores.map((k) => {
                        const color = tempBand(k.c).color;
                        return (
                          <Box
                            key={k.label} role="img" aria-label={`core ${k.label} ${fmtC(k.c)}`}
                            sx={{
                              height: 36, borderRadius: "8px", display: "flex", alignItems: "center", justifyContent: "center",
                              backgroundColor: tint(color, 0.22), border: `1px solid ${tint(color, 0.45)}`,
                            }}
                          >
                            <Typography variant="caption" sx={{ fontWeight: 600 }}>{Math.round(k.c)}</Typography>
                          </Box>
                        );
                      })}
                    </Box>
                    <Stack direction="row" spacing={1.5} sx={{ mt: 1, flexWrap: "wrap" }}>
                      {BANDS.map((b) => (
                        <Stack key={b.label} direction="row" spacing={0.5} sx={{ alignItems: "center" }}>
                          <Box sx={{ width: 10, height: 10, borderRadius: "2px", bgcolor: b.color }} />
                          <Typography variant="caption">{b.label}</Typography>
                        </Stack>
                      ))}
                    </Stack>
                  </>
                )}
              </Panel>
            )}
          </Grid>
          <Grid size={{ xs: 12, lg: 5 }}>
            {waiting ? <LoadingBlock height={220} /> : (
              <Panel title="System temperatures">
                <Stack direction="row" spacing={1} sx={{ flexWrap: "wrap", gap: 1 }}>
                  {c.system.filter((s) => s.c !== null).map((s) => <TempChip key={s.label} label={s.label} c={s.c} />)}
                </Stack>
              </Panel>
            )}
          </Grid>
          <Grid size={{ xs: 12, lg: 7 }}>
            {waiting ? <LoadingBlock height={220} /> : (
              <Panel title="PL1 and PL2">
                <GradientMeter label="PL1" value={c.packageW} max={c.pl1} valueText={fmtRatio(c.packageW, c.pl1, " W")} />
                <Box sx={{ mt: 1 }}>
                  <GradientMeter label="PL2" value={c.packageW} max={c.pl2} valueText={fmtRatio(c.packageW, c.pl2, " W")} />
                </Box>
                <ActuatorTable rows={c.limits} onOpen={open} onCurve={(r) => openCurve(r.key)} curveLabel={curveLabel} />
                {c.mmio.length > 0 && (
                  <>
                    <Typography variant="overline" component="div" sx={{ mt: 1 }}>MMIO limits</Typography>
                    <ActuatorTable rows={c.mmio} onOpen={open} onCurve={(r) => openCurve(r.key)} curveLabel={curveLabel} />
                  </>
                )}
              </Panel>
            )}
          </Grid>
          <Grid size={12}>
            {waiting ? <LoadingBlock height={220} /> : (
              <Panel title="Frequency controls">
                <ActuatorTable rows={globalFreq} onOpen={open} onCurve={(r) => openCurve(r.key)} curveLabel={curveLabel} />
                {FREQ_PATTERNS.map((pattern) => {
                  const keys = policyKeys(freqRows, pattern);
                  return (
                    <Accordion key={pattern} disableGutters>
                      <AccordionSummary expandIcon={<span aria-hidden>▾</span>}>
                        <Typography variant="subtitle2">{`${pattern} · ${keys.length} keys`}</Typography>
                      </AccordionSummary>
                      <AccordionDetails>
                        <ActuatorTable rows={keys} onOpen={open} onCurve={(r) => openCurve(r.key)} curveLabel={curveLabel} />
                      </AccordionDetails>
                    </Accordion>
                  );
                })}
              </Panel>
            )}
          </Grid>
        </Grid>
        <PageCurves title="CPU curves" rows={pageCurves(doc, status.data, (k) => ownerOf(k) === "cpu")} onEdit={openCurve} />
      </Dim>
      <SetDialog state={dialog} onEvent={onEvent} />
      <CurveDialog status={status.data}
        actuatorKey={curveKey} doc={doc} expect={expect} list={list.data} onClose={closeCurve}
        onResult={showNotice} reloadConfig={reloadConfig}
      />
    </Box>
  );
}
