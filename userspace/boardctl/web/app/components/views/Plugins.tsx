"use client";

import { useMemo, useState } from "react";
import { Box, Button, Chip, Collapse, Grid, Table, TableBody, TableCell, TableContainer, TableHead, TableRow, Typography } from "@mui/material";
import { actuatorRows, DASH } from "@/lib/board-model";
import { ownerOf, pageCurves, pluginBody, pluginRows } from "@/lib/pages-model";
import { COLOR, MONO } from "@/lib/tokens";
import { usePoll } from "@/components/usePoll";
import { sendBoardWrite, useBoardWrite } from "@/components/useBoardWrite";
import PreviewConfirm from "@/components/PreviewConfirm";
import SetDialog from "@/components/SetDialog";
import CurveDialog from "@/components/CurveDialog";
import PageCurves from "@/components/PageCurves";
import WriteNotice from "@/components/WriteNotice";
import { StatCard } from "@/components/kit/StatCard";
import { StatePill } from "@/components/kit/chips";
import { PluginIcon } from "@/components/kit/icons";
import { SectionHeader } from "@/components/kit/SectionHeader";
import { Dim, LoadingBlock, StaleChip } from "@/components/kit/states";
import { ActuatorTable } from "./ActuatorTable";
import { Panel } from "./Panel";

const KEYS_SHOWN = 6;

/** The plugin's actuator keys as chips; past six, the rest hide behind a toggle. */
function KeyChips({ keys }: { keys: string }) {
  const [open, setOpen] = useState(false);
  if (keys === DASH) return <>{DASH}</>;
  const all = keys.split(", ");
  const chip = (k: string) => (
    <Chip
      key={k}
      size="small"
      variant="outlined"
      label={k.slice(k.indexOf("/") + 1)}
      title={k}
      aria-label={k}
      sx={{ fontFamily: MONO, mr: 0.5, mb: 0.5 }}
    />
  );
  const rest = all.slice(KEYS_SHOWN);
  return (
    <Box>
      {all.slice(0, KEYS_SHOWN).map(chip)}
      {rest.length > 0 && (
        <>
          <Button size="small" onClick={() => setOpen((o) => !o)}>{open ? "show fewer" : `+${rest.length} more`}</Button>
          <Collapse in={open} unmountOnExit>
            <Box>{rest.map(chip)}</Box>
          </Collapse>
        </>
      )}
    </Box>
  );
}

export default function Plugins() {
  const status = usePoll("/api/board/status");
  const list = usePoll("/api/board/list");
  const rows = useMemo(() => pluginRows(status.data, list.data), [status.data, list.data]);
  const stale = status.stale || list.stale;
  const waiting = (status.data === null && !status.stale) || (list.data === null && !list.stale);
  // The switch previews the exact object it will send. Confirm posts that same string and nothing else.
  const [pending, setPending] = useState<{ name: string; body: string } | null>(null);
  const actuators = useMemo(() => actuatorRows(list.data, status.data), [list.data, status.data]);
  const otherRows = useMemo(
    () => actuators.filter((a) => ownerOf(a.key) === "plugins").sort((a, b) => (a.key < b.key ? -1 : a.key > b.key ? 1 : 0)),
    [actuators],
  );
  const board = useBoardWrite(actuators);
  const keepPlugins = (k: string) => ownerOf(k) === "plugins";

  const confirm = async () => {
    const p = pending;
    setPending(null);
    if (!p) return;
    const r = await sendBoardWrite(p.body);
    board.showNotice(r.ok ? `${p.name}: sent.` : `${p.name}: not sent, ${r.error}`, r.ok);
  };

  const running = rows.filter((r) => r.state === "running").length;
  const off = rows.filter((r) => r.state === "off" || r.state === "skipped").length;
  const faulted = rows.filter((r) => r.state === "faulted").length;

  return (
    <Box>
      <SectionHeader variant="page" title="Plugins" icon={<PluginIcon />} action={<StaleChip show={stale} />} />
      <WriteNotice text={board.notice} ok={board.noticeOk} onClose={() => board.setNotice(null)} />
      <Dim when={stale}>
        <Grid container spacing={2} sx={{ mb: 2 }}>
          {waiting ? (
            [0, 1, 2].map((i) => <Grid key={i} size={{ xs: 12, sm: 4 }}><LoadingBlock height={112} /></Grid>)
          ) : (
            <>
              <Grid size={{ xs: 12, sm: 4 }}>
                <StatCard label="Running" value={String(running)} caption={`of ${rows.length} plugins`} accent={COLOR.green} />
              </Grid>
              <Grid size={{ xs: 12, sm: 4 }}>
                <StatCard label="Off" value={String(off)} caption="switched off or skipped" accent={COLOR.slate} />
              </Grid>
              <Grid size={{ xs: 12, sm: 4 }}>
                <StatCard
                  label="Faulted"
                  value={String(faulted)}
                  caption={faulted > 0 ? "need attention" : "none"}
                  accent={faulted > 0 ? COLOR.red : COLOR.slate}
                />
              </Grid>
            </>
          )}
        </Grid>
        <Panel title="Plugins">
          {waiting ? <LoadingBlock height={300} /> : (
            <TableContainer>
              <Table size="small">
                <TableHead>
                  <TableRow>
                    <TableCell>Name</TableCell>
                    <TableCell>State</TableCell>
                    <TableCell>Keys</TableCell>
                    <TableCell>Error</TableCell>
                    <TableCell>Switch</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {rows.map((r) => (
                    <TableRow
                      key={r.name}
                      sx={r.state === "faulted" ? { "& td:first-of-type": { boxShadow: `inset 3px 0 0 ${COLOR.red}` } } : undefined}
                    >
                      <TableCell sx={{ fontFamily: MONO, fontWeight: 600 }}>{r.name}</TableCell>
                      <TableCell><StatePill state={r.state} /></TableCell>
                      <TableCell><KeyChips keys={r.keys} /></TableCell>
                      <TableCell>
                        {r.error ? <Typography component="span" variant="body2" style={{ color: COLOR.red }}>{r.error}</Typography> : DASH}
                      </TableCell>
                      <TableCell>
                        <Button
                          size="small"
                          variant="outlined"
                          color={r.enable ? "success" : "inherit"}
                          onClick={() => setPending({ name: r.name, body: pluginBody(r.name, r.enable) })}
                        >
                          {r.enable ? "Turn on" : "Turn off"}
                        </Button>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
          )}
        </Panel>
        <Panel title="Other controls">
          <ActuatorTable rows={otherRows} onOpen={board.open} onCurve={(r) => board.openCurve(r.key)} curveLabel={board.curveLabel} />
        </Panel>
        <PageCurves title="Other curves" rows={pageCurves(board.doc, status.data, keepPlugins)} onEdit={board.openCurve} />
      </Dim>
      <SetDialog state={board.dialog} onEvent={board.onEvent} />
      <CurveDialog status={status.data}
        actuatorKey={board.curveKey} doc={board.doc} expect={board.expect} list={list.data} onClose={board.closeCurve}
        onResult={board.showNotice} reloadConfig={board.reloadConfig}
      />
      <PreviewConfirm
        open={pending !== null}
        title={`Plugin ${pending?.name ?? ""}`}
        body={pending?.body ?? ""}
        onConfirm={() => void confirm()}
        onCancel={() => setPending(null)}
      />
    </Box>
  );
}
