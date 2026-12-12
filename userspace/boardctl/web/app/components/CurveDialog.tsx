"use client";

import { useState } from "react";
import { Button, Dialog, DialogActions, DialogContent, DialogTitle, TextField, Typography } from "@mui/material";
import { asObject, finiteNumber } from "@/lib/board-model";
import { curveProblem, curveWriteBody, activeCurve, newCurve, type Curve } from "@/lib/curve-config";
import type { Point } from "@/lib/curve";
import { boundsOf, isStaleRefusal, notDriven } from "@/lib/pages-model";
import { NotDrivenChip } from "@/components/PageCurves";
import CurveEditor from "@/components/CurveEditor";
import PreviewConfirm from "@/components/PreviewConfirm";
import { sendBoardWrite } from "@/components/useBoardWrite";

type Props = {
  actuatorKey: string | null;
  doc: unknown;
  expect: unknown;
  list: unknown;
  status: unknown;  // the status reply: its requests say whether the policy drives this key
  onClose: () => void;
  onResult: (text: string, ok: boolean) => void;
  reloadConfig: () => void;
};

type Draft = { input: string; hysteresis: string; holdS: string; points: Point[] };

const STALE = "The config changed since it was read. It was reloaded and nothing was written.";

/** View, edit and preview the active policy profile's curve for one actuator key. Nothing is sent without Confirm. */
export default function CurveDialog(props: Props) {
  if (props.actuatorKey === null) return null;
  // Keyed by the key, so each open starts from a fresh view with no draft or preview.
  return <CurveBody {...props} actuatorKey={props.actuatorKey} key={props.actuatorKey} />;
}

function CurveBody({ actuatorKey: key, doc, expect, list, status, onClose, onResult, reloadConfig }: Props & { actuatorKey: string }) {
  const { profile, curve } = activeCurve(doc, key);
  const bounds = boundsOf(list, key);
  const inert = notDriven(status, key);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [body, setBody] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const beginEdit = (from: Curve) =>
    setDraft({
      input: from.input,
      hysteresis: from.hysteresis === undefined ? "" : String(from.hysteresis),
      holdS: from.hold_s === undefined ? "" : String(from.hold_s),
      points: from.points,
    });

  // Any change drops an earlier preview and problem.
  const edit = (patch: Partial<Draft>) => {
    setDraft((d) => (d === null ? d : { ...d, ...patch }));
    setProblem(null);
    setBody(null);
  };

  const candidateOf = (d: Draft): Curve => {
    const h = d.hysteresis.trim() === "" ? undefined : Number(d.hysteresis);
    const hold = d.holdS.trim() === "" ? undefined : Number(d.holdS);
    return { input: d.input, points: d.points, ...(h === undefined ? {} : { hysteresis: h }), ...(hold === undefined ? {} : { hold_s: hold }) };
  };

  const preview = () => {
    if (draft === null || bounds === null) return;
    const candidate = candidateOf(draft);
    const p = curveProblem(candidate, bounds);
    if (p !== null) {
      setProblem(p);
      setBody(null);
      return;
    }
    const b = curveWriteBody(doc, expect, key, candidate);
    if (b === null) {
      setProblem("The config is not loaded, so nothing can be sent.");
      setBody(null);
      return;
    }
    setProblem(null);
    setBody(b);
  };

  // One Confirm sends one config_put. PreviewConfirm ignores a second click, and Preview is disabled while
  // busy, so no second send can start. A stale refusal reloads and is never retried.
  const confirm = async () => {
    if (body === null) return;
    const sentBody = body;
    setBody(null);
    setBusy(true);
    const r = await sendBoardWrite(sentBody);
    setBusy(false);
    if (r.ok) {
      onResult(`${key}: curve saved.`, true);
      reloadConfig();
      onClose();
    } else if (isStaleRefusal(r.error)) {
      onResult(STALE, false);
      reloadConfig();
      onClose();
    } else {
      onResult(`${key}: curve not saved, ${r.error}`, false);
    }
  };

  const now = finiteNumber(asObject(asObject(list).readings)[draft?.input ?? ""]);
  const act = asObject(asObject(asObject(list).actuators)[key]);
  const isTemp = draft !== null && /temp/.test(draft.input);

  return (
    <Dialog open fullWidth maxWidth="md" onClose={onClose}>
      <DialogTitle>{`Curve: ${key}`}</DialogTitle>
      <DialogContent>
        {inert !== null && (
          <Typography variant="body2" component="div" sx={{ mb: 1 }}>
            <NotDrivenChip label={inert} />{" "}
            {`A saved curve does nothing on ${key} until it is managed and its request is none, transient or hold.`}
          </Typography>
        )}
        {profile === null && <Typography variant="body2">The config has no active policy profile.</Typography>}
        {bounds === null && (
          <Typography variant="body2">{`${key} has no range in the list, so a curve cannot be checked.`}</Typography>
        )}
        {draft === null && curve !== null && (
          <>
            <Typography variant="body2">{`Profile ${profile} · input ${curve.input}`}</Typography>
            {curve.hysteresis !== undefined && <Typography variant="body2">{`Hysteresis ${curve.hysteresis}`}</Typography>}
            {curve.hold_s !== undefined && <Typography variant="body2">{`hold_s ${curve.hold_s}`}</Typography>}
            <Typography variant="body2">{`Points ${curve.points.map(([x, y]) => `${x} → ${y}`).join(", ")}`}</Typography>
          </>
        )}
        {draft === null && curve === null && profile !== null && (
          <Typography variant="body2">{`No curve for ${key} in profile ${profile}.`}</Typography>
        )}
        {draft !== null && bounds !== null && (
          <>
            <TextField
              label="Input" margin="normal" fullWidth value={draft.input}
              onChange={(e) => edit({ input: e.target.value })}
              helperText="A reading key, such as ec/temp_board2"
              slotProps={{ htmlInput: { "aria-label": "Input" } }}
            />
            <TextField
              label="Hysteresis" margin="normal" fullWidth value={draft.hysteresis}
              onChange={(e) => edit({ hysteresis: e.target.value })}
              helperText="Optional, a number of 0 or more"
              slotProps={{ htmlInput: { inputMode: "decimal", "aria-label": "Hysteresis" } }}
            />
            <TextField
              label="hold_s" margin="normal" fullWidth value={draft.holdS}
              onChange={(e) => edit({ holdS: e.target.value })}
              helperText="Optional, seconds from 0 to 3600"
              slotProps={{ htmlInput: { inputMode: "decimal", "aria-label": "hold_s" } }}
            />
            <CurveEditor
              label={`${key} curve`}
              points={draft.points}
              bounds={bounds}
              onChange={(next) => edit({ points: next })}
              now={now}
              unit={isTemp ? " °C" : ""}
              floor={finiteNumber(act.floor)}
              actual={finiteNumber(act.value)}
            />
            {problem !== null && <Typography variant="body2" color="error">{problem}</Typography>}
          </>
        )}
      </DialogContent>
      <DialogActions>
        {draft === null && curve !== null && bounds !== null && (
          <Button onClick={() => beginEdit(curve)}>Edit</Button>
        )}
        {draft === null && curve === null && bounds !== null && profile !== null && (
          <Button onClick={() => beginEdit(newCurve(bounds))}>Add</Button>
        )}
        {draft !== null && <Button variant="contained" disabled={busy} onClick={preview}>Preview</Button>}
        <Button onClick={onClose}>Close</Button>
      </DialogActions>
      <PreviewConfirm
        open={body !== null}
        title={`Confirm curve for ${key}`}
        body={body ?? ""}
        onConfirm={() => void confirm()}
        onCancel={() => setBody(null)}
      />
    </Dialog>
  );
}
