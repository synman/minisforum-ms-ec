"use client";

import { useMemo } from "react";
import { Box, Chip, Grid, Stack, Typography } from "@mui/material";
import { PieChart } from "@mui/x-charts/PieChart";
import { actuatorRows, type ActuatorRow } from "@/lib/board-model";
import { ownerOf, pageCurves } from "@/lib/pages-model";
import { ecoflowView } from "@/lib/ecoflow-model";
import { fmtDuration, fmtPct, fmtW } from "@/lib/format";
import { COLOR, ENTITY } from "@/lib/tokens";
import { ActuatorTable } from "./ActuatorTable";
import { Panel } from "./Panel";
import { StatCard } from "@/components/kit/StatCard";
import { GradientMeter } from "@/components/kit/GradientMeter";
import { StatePill } from "@/components/kit/chips";
import { BatteryIcon } from "@/components/kit/icons";
import { SectionHeader } from "@/components/kit/SectionHeader";
import { Dim, EmptyState, LoadingBlock, StaleChip } from "@/components/kit/states";
import { seriesOf, useHistory } from "@/components/kit/useHistory";
import { usePoll } from "@/components/usePoll";
import { useBoardWrite } from "@/components/useBoardWrite";
import SetDialog from "@/components/SetDialog";
import CurveDialog from "@/components/CurveDialog";
import PageCurves from "@/components/PageCurves";
import WriteNotice from "@/components/WriteNotice";

const HISTORY_KEYS = ["ecoflow/soc_percent", "ecoflow/input_watts", "ecoflow/output_watts"];

const switchNow = (row: ActuatorRow) => <StatePill state={row.value === 1 ? "on" : "off"} />;

export default function Ecoflow() {
  const status = usePoll("/api/board/status");
  const list = usePoll("/api/board/list");
  const rows = useMemo(() => actuatorRows(list.data, status.data), [list.data, status.data]);
  const { dialog, notice, setNotice, noticeOk, showNotice, open, onEvent, curveKey, openCurve, closeCurve, doc, expect, reloadConfig, curveLabel } = useBoardWrite(rows);
  const e = useMemo(() => ecoflowView(list.data, status.data), [list.data, status.data]);
  const { rows: history } = useHistory(HISTORY_KEYS, 3600);
  const stale = status.stale || list.stale;
  const waiting = list.data === null && !list.stale;
  const inputSum = (e.acInW ?? 0) + (e.solarInW ?? 0);
  const markers = [
    ...(e.minDischarge === null ? [] : [{ at: e.minDischarge, label: `min discharge ${e.minDischarge}%`, color: COLOR.red }]),
    ...(e.reserve === null ? [] : [{ at: e.reserve, label: `backup reserve ${e.reserve}%`, color: COLOR.amber }]),
    ...(e.maxCharge === null ? [] : [{ at: e.maxCharge, label: `max charge ${e.maxCharge}%`, color: COLOR.green }]),
  ];
  const groups = e.groups.length > 0 ? e.groups : [{ title: "Actuators", rows: [] }];

  return (
    <Box>
      <SectionHeader variant="page" title="EcoFlow" icon={<BatteryIcon />} action={<StaleChip show={stale} />} />
      <WriteNotice text={notice} ok={noticeOk} onClose={() => setNotice(null)} />
      <Dim when={stale}>
        <Grid container spacing={2} sx={{ mb: 2 }}>
          <Grid size={{ xs: 12, sm: 6, lg: 3 }}>
            {waiting ? <LoadingBlock height={150} /> : (
              <StatCard
                label="Battery" value={fmtPct(e.soc)}
                caption={`reserve ${fmtPct(e.reserve)} · min ${fmtPct(e.minDischarge)}`} accent={ENTITY.ecoflow}
                gauge={{ value: e.soc === null ? null : Math.round(e.soc), max: 100, gradient: "battery" }}
                spark={seriesOf(history, "ecoflow/soc_percent")}
              />
            )}
          </Grid>
          <Grid size={{ xs: 12, sm: 6, lg: 3 }}>
            {waiting ? <LoadingBlock height={150} /> : (
              <StatCard
                label="Input" value={fmtW(e.inputW)}
                caption={`AC ${fmtW(e.acInW)} · solar ${fmtW(e.solarInW)}`} accent={COLOR.cyan}
                spark={seriesOf(history, "ecoflow/input_watts")}
              />
            )}
          </Grid>
          <Grid size={{ xs: 12, sm: 6, lg: 3 }}>
            {waiting ? <LoadingBlock height={150} /> : (
              <StatCard label="Output" value={fmtW(e.outputW)} caption="to the board supply" accent={COLOR.violet} />
            )}
          </Grid>
          <Grid size={{ xs: 12, sm: 6, lg: 3 }}>
            {waiting ? <LoadingBlock height={150} /> : (
              <StatCard
                label="Runtime" value={fmtDuration(e.dischargeMin)}
                caption={`discharge remaining · data ${e.ageS === null ? "—" : `${Math.round(e.ageS)} s`} old`}
                accent={COLOR.amber}
              />
            )}
          </Grid>
        </Grid>

        <Grid container spacing={2}>
          <Grid size={{ xs: 12, md: 7 }}>
            {waiting ? <LoadingBlock height={220} /> : (
              <Panel title="Battery">
                <GradientMeter
                  label="state of charge" value={e.soc} max={100} valueText={fmtPct(e.soc)} gradient="battery" markers={markers}
                />
                <Stack direction="row" spacing={1} sx={{ mt: 1.5, flexWrap: "wrap", gap: 1 }}>
                  {e.flags.map((f) => (
                    <Chip
                      key={f.label} size="small" color={f.on ? "success" : "default"}
                      label={f.on ? f.label : `${f.label} off`}
                    />
                  ))}
                </Stack>
              </Panel>
            )}
          </Grid>
          <Grid size={{ xs: 12, md: 5 }}>
            {waiting ? <LoadingBlock height={220} /> : (
              <Panel title="Input mix">
                {inputSum === 0 ? (
                  <EmptyState text="no input power" height={180} />
                ) : (
                  <>
                    <PieChart
                      height={180} hideLegend
                      series={[{
                        innerRadius: 52, outerRadius: 80, paddingAngle: 2, cornerRadius: 4,
                        data: [
                          { id: "ac", label: "AC", value: e.acInW ?? 0, color: COLOR.cyan },
                          { id: "solar", label: "Solar", value: e.solarInW ?? 0, color: ENTITY.solar },
                        ],
                      }]}
                    />
                    <Stack direction="row" spacing={2} sx={{ mt: 1 }}>
                      <Typography variant="body2">{`AC ${fmtW(e.acInW)}`}</Typography>
                      <Typography variant="body2">{`Solar ${fmtW(e.solarInW)}`}</Typography>
                    </Stack>
                  </>
                )}
              </Panel>
            )}
          </Grid>
          <Grid size={12}>
            {waiting ? <LoadingBlock height={220} /> : groups.map((group) => (
              <Panel key={group.title} title={group.title}>
                <ActuatorTable
                  rows={group.rows} onOpen={open} onCurve={(r) => openCurve(r.key)} curveLabel={curveLabel}
                  renderNow={group.title === "Switches" ? switchNow : undefined}
                />
              </Panel>
            ))}
          </Grid>
        </Grid>
        <PageCurves title="EcoFlow curves" rows={pageCurves(doc, status.data, (k) => ownerOf(k) === "ecoflow")} onEdit={openCurve} />
      </Dim>
      <SetDialog state={dialog} onEvent={onEvent} />
      <CurveDialog status={status.data}
        actuatorKey={curveKey} doc={doc} expect={expect} list={list.data} onClose={closeCurve}
        onResult={showNotice} reloadConfig={reloadConfig}
      />
    </Box>
  );
}
