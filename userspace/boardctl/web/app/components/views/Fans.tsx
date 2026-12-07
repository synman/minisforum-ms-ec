"use client";

import { useMemo, useState } from "react";
import { Alert, Box, Button, Stack, Table, TableBody, TableCell, TableHead, TableRow, Typography } from "@mui/material";
import { DASH, FAN_ROWS, fanRows, finiteNumber, asObject } from "@/lib/board-model";
import { curveFault, diffRows, type DiffRow, type Point } from "@/lib/curve";
import { boundsOf, configOf, configPutBody, isStaleRefusal, policyCurves, type CurveEntry } from "@/lib/pages-model";
import { usePoll } from "@/components/usePoll";
import { sendBoardWrite } from "@/components/useBoardWrite";
import CurveEditor from "@/components/CurveEditor";
import PreviewConfirm from "@/components/PreviewConfirm";
import { Panel } from "./Panel";

type Preview = { body: string; rows: DiffRow[] };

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
  const fans = useMemo(() => fanRows(list.data, status.data), [list.data, status.data]);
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
  const [notice, setNotice] = useState<{ text: string; ok: boolean } | null>(null);

  const pointsFor = (c: CurveEntry) => edits[c.key] ?? c.points;

  const edit = (key: string, next: Point[]) => {
    setWork({ base: baseline, points: { ...edits, [key]: next } });
    setPv({ base: baseline, map: withoutKey(preview, key) });
  };

  const previewCurve = (c: CurveEntry) => {
    const bounds = boundsOf(list.data, c.key);
    if (bounds === null) return setNotice({ text: `${c.key}: its actuator is not in the list, so the curve cannot be checked.`, ok: false });
    const pts = pointsFor(c);
    const fault = curveFault({ ...c.curve, points: pts }, bounds);
    if (fault !== null) return setNotice({ text: `${c.key}: ${fault}. Nothing to preview.`, ok: false });
    const body = policy === null ? null : configPutBody(doc, expect, policy.profile, c.key, pts);
    if (body === null) return setNotice({ text: `${c.key}: the config entry has no such curve, so nothing can be sent.`, ok: false });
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
      setNotice({ text: `${key}: saved.`, ok: true });
      config.reload();
    } else if (isStaleRefusal(r.error)) {
      setNotice({ text: "The config changed since it was read. It was reloaded and nothing was written.", ok: false });
      config.reload();
    } else {
      setNotice({ text: `${key}: not saved, ${r.error}`, ok: false });
    }
  };

  const confirming = confirmKey !== null ? preview[confirmKey] : undefined;

  return (
    <Box>
      {notice && <Alert severity={notice.ok ? "success" : "warning"} sx={{ mb: 2 }}>{notice.text}</Alert>}
      <Button size="small" onClick={config.reload} sx={{ mb: 2 }}>Reload config</Button>
      <Panel title="Fans">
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
            {fans.map((f) => (
              <TableRow key={f.name}>
                <TableCell>{f.name}</TableCell>
                <TableCell align="right">{f.rpm}</TableCell>
                <TableCell align="right">{f.pwm}</TableCell>
                <TableCell>{f.drivenBy}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </Panel>

      {policy === null ? (
        <Panel title="Curves">
          <Typography variant="body2" color="text.secondary">
            No policy curves in the config entry{doc === null ? " (the entry is absent)" : ""}.
          </Typography>
        </Panel>
      ) : (
        policy.curves.map((c) => {
          const bounds = boundsOf(list.data, c.key);
          const pv = preview[c.key];
          const current = pointsFor(c);
          return (
            <Panel key={c.key} title={curveTitle(c)}>
              {bounds === null ? (
                <Typography variant="body2" color="text.secondary">
                  {c.key} is not in the actuator list, so this curve is shown read-only.
                </Typography>
              ) : (
                <CurveEditor
                  label={`${c.key} points`}
                  points={current}
                  bounds={bounds}
                  onChange={(next) => edit(c.key, next)}
                  now={finiteNumber(asObject(asObject(list.data).readings)[String(c.curve.input)])}
                />
              )}
              <Typography variant="caption" color="text.secondary" component="div">
                Drag points to edit. Values snap to whole degrees and PWM steps.
              </Typography>
              <Typography variant="caption" color="text.secondary">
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
                        <TableRow key={r.index} sx={r.changed ? { fontWeight: 600 } : undefined}>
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
        })
      )}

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
