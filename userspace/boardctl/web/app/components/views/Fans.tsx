"use client";

import { useMemo, useState } from "react";
import { Box, Button, Chip, Grid, Stack, Table, TableBody, TableCell, TableHead, TableRow, Typography } from "@mui/material";
import { DASH, FAN_ROWS, actuatorRows, asObject, fanUi, finiteNumber } from "@/lib/board-model";
import { curveFault, diffRows, type DiffRow, type Point } from "@/lib/curve";
import { curveValueAt, fanViews } from "@/lib/fan-model";
import { fmtC, fmtInt } from "@/lib/format";
import { boundsOf, configOf, configPutBody, isStaleRefusal, ownerOf, pageCurves, policyCurves, type CurveEntry } from "@/lib/pages-model";
import { COLOR } from "@/lib/tokens";
import { usePoll } from "@/components/usePoll";
import { sendBoardWrite, useBoardWrite } from "@/components/useBoardWrite";
import CurveEditor from "@/components/CurveEditor";
import CurveDialog from "@/components/CurveDialog";
import PageCurves from "@/components/PageCurves";
import PreviewConfirm from "@/components/PreviewConfirm";
import SetDialog from "@/components/SetDialog";
import WriteNotice from "@/components/WriteNotice";
import { FanTile } from "@/components/kit/FanTile";
import { SectionHeader } from "@/components/kit/SectionHeader";
import { seriesOf, useHistory } from "@/components/kit/useHistory";
import { ActuatorTable } from "./ActuatorTable";
import { Panel } from "./Panel";

type Preview = { body: string; rows: DiffRow[] };

const HISTORY_KEYS = [
  "ec/fan_cpu", "ec/fan_sys1", "ec/fan_sys2", "xe-b70/fan_rpm", "nvml-fan/blackwell_fan_rpm", "nvml-fan/ada_fan_rpm",
  "ec/pwm1", "ec/pwm2", "ec/pwm3", "ec/pwm4", "xe-b70/fan", "nvml-fan/blackwell_fan", "nvml-fan/ada_fan",
];
const WINDOW_S = 900;

/** `<fan> curve · input <input>`, plus the hysteresis when the curve has a numeric one. */
function curveTitle(c: CurveEntry): string {
  const name = FAN_ROWS.find((f) => f.pwm === c.key)?.name ?? c.key;
  const hysteresis = finiteNumber(c.curve.hysteresis);
  const hyst = hysteresis === null ? "" : ` · hysteresis ${Math.round(hysteresis)} °C`;
  return `${name} curve · input ${String(c.curve.input ?? DASH)}${hyst}`;
}

function withoutKey<T>(map: Record<string, T>, key: string): Record<string, T> {
  const out = { ...map };
  delete out[key];
  return out;
}

export default function Fans() {
  const status = usePoll("/api/board/status");
  const list = usePoll("/api/board/list");
  const config = usePoll("/api/board/config", null);
  const views = useMemo(() => fanViews(list.data, status.data), [list.data, status.data]);
  const history = useHistory(HISTORY_KEYS, WINDOW_S);
  const pol = asObject(asObject(asObject(status.data).clients).policy);
  const profile = String(pol.profile ?? DASH);
  const period = finiteNumber(pol.period_s);
  const dwell = finiteNumber(pol.dwell_s);
  const { doc, expect } = configOf(config.data);
  const policy = policyCurves(doc);
  const baseline = JSON.stringify(policy?.curves.map((c) => [c.key, c.points]) ?? null);

  // Edits and previews belong to one config baseline. A new baseline (a reload that moved the entry)
  // leaves them behind by construction, so there is no effect to race with a user's first edit.
  const [work, setWork] = useState<{ base: string; points: Record<string, Point[]> }>({ base: "", points: {} });
  const [pv, setPv] = useState<{ base: string; map: Record<string, Preview> }>({ base: "", map: {} });
  const edits = work.base === baseline ? work.points : {};
  const preview = pv.base === baseline ? pv.map : {};
  const [confirmKey, setConfirmKey] = useState<string | null>(null);
  const actuators = useMemo(() => actuatorRows(list.data, status.data), [list.data, status.data]);
  const { dialog, notice, setNotice, noticeOk, showNotice, open, onEvent, curveKey, openCurve, closeCurve, reloadConfig, curveLabel } = useBoardWrite(actuators, config.reload);
  // Any config change the page makes moves the signature the page and the Set dialog both hold, so both reload.
  const reloadBoth = () => {
    config.reload();
    reloadConfig();
  };

  const pointsFor = (c: CurveEntry) => edits[c.key] ?? c.points;

  const edit = (key: string, next: Point[]) => {
    setWork({ base: baseline, points: { ...edits, [key]: next } });
    setPv({ base: baseline, map: withoutKey(preview, key) });
  };

  const previewCurve = (c: CurveEntry) => {
    const bounds = boundsOf(list.data, c.key);
    if (bounds === null) return showNotice(`${c.key}: its actuator is not in the list, so the curve cannot be checked.`, false);
    const pts = pointsFor(c);
    const fault = curveFault({ ...c.curve, points: pts }, bounds);
    if (fault !== null) return showNotice(`${c.key}: ${fault}. Nothing to preview.`, false);
    const body = policy === null ? null : configPutBody(doc, expect, policy.profile, c.key, pts);
    if (body === null) return showNotice(`${c.key}: the config entry has no such curve, so nothing can be sent.`, false);
    setNotice(null);
    setPv({ base: baseline, map: { ...preview, [c.key]: { body, rows: diffRows(c.points, pts) } } });
  };

  // One Confirm sends one config_put. A stale refusal reloads and is never retried.
  const save = async (key: string) => {
    const p = preview[key];
    setConfirmKey(null);
    if (!p) return;
    setPv((cur) => ({ base: baseline, map: withoutKey(cur.base === baseline ? cur.map : {}, key) }));
    const r = await sendBoardWrite(p.body);
    if (r.ok) {
      showNotice(`${key}: saved.`, true);
      reloadBoth();
    } else if (isStaleRefusal(r.error)) {
      showNotice("The config changed since it was read. It was reloaded and nothing was written.", false);
      reloadBoth();
    } else {
      showNotice(`${key}: not saved, ${r.error}`, false);
    }
  };

  const confirming = confirmKey !== null ? preview[confirmKey] : undefined;

  const isFanCurve = (c: CurveEntry) => FAN_ROWS.some((f) => f.pwm === c.key);

  const renderCurve = (c: CurveEntry) => {
    const bounds = boundsOf(list.data, c.key);
    const pv = preview[c.key];
    const current = pointsFor(c);
    const view = views.find((v) => v.dutyKey === c.key);
    const act = asObject(asObject(asObject(list.data).actuators)[c.key]);
    const now = finiteNumber(asObject(asObject(list.data).readings)[String(c.curve.input)]);
    const floor = finiteNumber(act.floor);
    const actual = finiteNumber(act.value);
    const dutyMax = view?.dutyMax ?? 255;
    const target = now === null ? null : curveValueAt(current, now);
    const tempInput = /temp/.test(String(c.curve.input));
    return (
      <Panel key={c.key} title={curveTitle(c)} accent={view?.color}>
        <Stack direction="row" spacing={1} sx={{ mb: 1, flexWrap: "wrap" }}>
          {now !== null && <Chip size="small" label={`input ${tempInput ? fmtC(now) : fmtInt(now)}`} />}
          {target !== null && <Chip size="small" label={`target ${Math.round(target)}`} />}
          {actual !== null && (
            <Chip size="small" label={`now ${actual}${dutyMax === 255 ? ` (${Math.round((actual * 100) / 255)}%)` : ""}`} />
          )}
          {floor !== null && <Chip size="small" label={`floor ${floor}`} />}
        </Stack>
        {bounds === null ? (
          <Typography variant="body2" color="textSecondary">
            {c.key} is not in the actuator list, so this curve is shown read-only.
          </Typography>
        ) : (
          <CurveEditor
            label={`${c.key} points`}
            points={current}
            bounds={bounds}
            onChange={(next) => edit(c.key, next)}
            now={now}
            unit={tempInput ? " °C" : ""}
            floor={floor}
            actual={actual}
            accent={view?.color}
          />
        )}
        <Typography variant="caption" color="textSecondary" component="div">
          Drag points to edit. Values snap to whole degrees and PWM steps.
        </Typography>
        <Typography variant="caption" color="textSecondary">
          Points: {current.map((p) => `${p[0]}→${p[1]}`).join("  ")}
        </Typography>
        <Stack direction="row" spacing={1} sx={{ mt: 1 }}>
          <Button size="small" disabled={bounds === null} onClick={() => previewCurve(c)}>Preview changes</Button>
          <Button size="small" variant="contained" disabled={!pv} onClick={() => setConfirmKey(c.key)}>Save curve</Button>
        </Stack>
        {pv && (
          <Box sx={{ mt: 1 }}>
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>#</TableCell>
                  <TableCell>Was</TableCell>
                  <TableCell>Now</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {pv.rows.map((r) => (
                  <TableRow key={r.index} sx={r.changed ? { "& td": { color: COLOR.amber, fontWeight: 600 } } : undefined}>
                    <TableCell>{r.index}</TableCell>
                    <TableCell>{r.old ? `${r.old[0]}, ${r.old[1]}` : DASH}</TableCell>
                    <TableCell>{r.next ? `${r.next[0]}, ${r.next[1]}` : DASH}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            <Typography variant="caption" component="pre" sx={{ whiteSpace: "pre-wrap", wordBreak: "break-all" }}>{pv.body}</Typography>
          </Box>
        )}
      </Panel>
    );
  };

  return (
    <Box>
      <WriteNotice text={notice} ok={noticeOk} onClose={() => setNotice(null)} />
      <Stack direction="row" spacing={1} sx={{ mb: 2, alignItems: "center", flexWrap: "wrap" }}>
        <Chip size="small" color="primary" label={`profile ${profile}`} />
        {period !== null && <Chip size="small" label={`period ${Math.round(period)} s`} />}
        {dwell !== null && <Chip size="small" label={`dwell ${Math.round(dwell)} s`} />}
        <Button size="small" onClick={reloadBoth}>Reload config</Button>
      </Stack>

      <SectionHeader title="Fans" />
      <Grid container spacing={2} sx={{ mb: 3 }}>
        {views.map((v) => (
          <Grid key={v.id} size={{ xs: 12, sm: 6, md: 4, lg: 3 }}>
            <FanTile fan={v} spark={seriesOf(history.rows, v.rpmKey ?? v.dutyKey)} />
          </Grid>
        ))}
      </Grid>

      <SectionHeader title="Fan controls" />
      <ActuatorTable
        rows={FAN_ROWS.filter((f) => !fanUi(status.data).hidden.has(f.pwm)).flatMap((f) => actuators.filter((a) => a.key === f.pwm))}
        onOpen={open} onCurve={(r) => openCurve(r.key)} curveLabel={curveLabel}
      />

      <SectionHeader title="Curves" subtitle={`profile ${profile}`} />
      {policy === null ? (
        <Typography variant="body2" color="textSecondary">
          No policy curves in the config entry{doc === null ? " (the entry is absent)" : ""}.
        </Typography>
      ) : (
        <Grid container spacing={2}>
          {policy.curves.filter(isFanCurve).map((c) => (
            <Grid key={c.key} size={{ xs: 12, lg: 6 }}>{renderCurve(c)}</Grid>
          ))}
        </Grid>
      )}
      <PageCurves
        title="All fan curves" rows={pageCurves(doc, status.data, (k) => ownerOf(k) === "fans")} onEdit={openCurve}
      />

      <SetDialog state={dialog} onEvent={onEvent} />
      <CurveDialog status={status.data}
        actuatorKey={curveKey} doc={doc} expect={expect} list={list.data} onClose={closeCurve}
        onResult={showNotice} reloadConfig={reloadBoth}
      />
      <PreviewConfirm
        open={confirmKey !== null && confirming !== undefined}
        title={`Save ${confirmKey ?? ""} curve`}
        body={confirming?.body ?? ""}
        onConfirm={() => confirmKey !== null && void save(confirmKey)}
        onCancel={() => setConfirmKey(null)}
      />
    </Box>
  );
}
