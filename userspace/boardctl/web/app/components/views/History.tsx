"use client";

import { useEffect, useMemo, useState } from "react";
import { Card, CardContent, Grid, Stack, ToggleButton, ToggleButtonGroup, Typography } from "@mui/material";
import { asObject, finiteNumber, fanUi } from "@/lib/board-model";
import { fmtW } from "@/lib/format";
import { COLOR } from "@/lib/tokens";
import { GROUPS, HISTORY_KEYS, WINDOWS, downsample, visibleGroups, type Group } from "@/lib/history-model";
import { usePoll } from "@/components/usePoll";
import { Dim, LoadingBlock, StaleChip } from "@/components/kit/states";
import { HistoryIcon } from "@/components/kit/icons";
import { SectionHeader } from "@/components/kit/SectionHeader";
import { TimeSeriesChart } from "@/components/kit/TimeSeriesChart";
import type { HistoryRow } from "@/components/kit/useHistory";

type Row = HistoryRow;
type RefLine = { y: number; label: string; color: string };
type AxisItem = { axisId: string | number; dataIndex: number };

const POLL_MS = 30_000;
const STALE_S = 300;
const MAX_POINTS = 720;
const NY = "America/New_York";
const HHMMSS_ZONE = new Intl.DateTimeFormat("en-US", {
  timeZone: NY,
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
  timeZoneName: "short",
});

const TEMP_BANDS: RefLine[] = [
  { y: 85, label: "critical band 85 °C", color: COLOR.red },
  { y: 75, label: "hot band 75 °C", color: COLOR.orange },
];

function refLinesOf(g: Group, budget: number | null): RefLine[] {
  if (g.title === "Temperatures °C") return TEMP_BANDS;
  if (g.title === "Power W" && budget !== null) return [{ y: budget, label: `budget ${fmtW(budget)}`, color: COLOR.red }];
  return [];
}

function yMaxOf(g: Group, budget: number | null): number | undefined {
  return g.title === "Power W" && budget !== null ? budget * 1.05 : g.yMax;
}

export default function History() {
  const [windowS, setWindowS] = useState(WINDOWS[1].seconds);
  const [reply, setReply] = useState<Row[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [hl, setHl] = useState<AxisItem[]>([]);
  const status = usePoll("/api/board/status");
  const budget = finiteNumber(asObject(status.data).budget_w);
  const groups = useMemo(() => visibleGroups(GROUPS, fanUi(status.data).hidden), [status.data]);

  useEffect(() => {
    let alive = true;
    const load = async () => {
      const since = Math.floor(Date.now() / 1000) - windowS;
      try {
        const res = await fetch("/api/history", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ keys: HISTORY_KEYS, since, limit: 5000 }),
          cache: "no-store",
        });
        if (res.status === 401) {
          window.location.assign("/signin");
          return;
        }
        const body = (await res.json()) as { ok?: boolean; rows?: Row[]; error?: string };
        if (!res.ok || body.ok === false || !Array.isArray(body.rows)) {
          throw new Error(body.error ?? `status ${res.status}`);
        }
        if (alive) {
          setReply(body.rows);
          setError(null);
        }
      } catch (err) {
        if (alive) setError(err instanceof Error ? err.message : String(err));
      }
    };
    void load();
    const id = setInterval(load, POLL_MS);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, [windowS]);

  const rows = reply ?? [];
  const shown = useMemo(() => downsample(reply ?? [], MAX_POINTS), [reply]);
  const newest = rows[rows.length - 1];
  const nowS = Date.now() / 1000;
  const caption = reply === null ? null : newest === undefined
    ? "no rows in this window"
    : `${rows.length} rows · newest ${HHMMSS_ZONE.format(new Date(newest.t * 1000))}`;

  return (
    <Stack spacing={2}>
      <SectionHeader
        variant="page"
        title="History"
        icon={<HistoryIcon />}
        action={(
          <Stack direction="row" spacing={1} sx={{ alignItems: "center", flexWrap: "wrap", rowGap: 0.5 }}>
            <StaleChip show={error !== null} />
            <ToggleButtonGroup
              exclusive
              size="small"
              value={windowS}
              onChange={(_, v: number | null) => {
                if (v !== null) setWindowS(v);
              }}
            >
              {WINDOWS.map((w) => (
                <ToggleButton key={w.label} value={w.seconds}>{w.label}</ToggleButton>
              ))}
            </ToggleButtonGroup>
            {caption !== null && <Typography variant="caption" color="textSecondary">{caption}</Typography>}
          </Stack>
        )}
      />
      <Dim when={error !== null}>
        <Grid container spacing={2}>
          {groups.map((g) => (
            <Grid key={g.title} size={{ xs: 12, xl: 6 }}>
              <Card sx={{ height: "100%" }}>
                <CardContent>
                  {reply === null ? <LoadingBlock height={300} /> : (
                    <TimeSeriesChart
                      title={g.title}
                      unit={g.unit}
                      rows={shown}
                      series={g.series}
                      yMin={g.yMin}
                      yMax={yMaxOf(g, budget)}
                      refLines={refLinesOf(g, budget)}
                      startS={nowS - windowS}
                      endS={nowS}
                      height={260}
                      highlighted={hl}
                      onHighlight={setHl}
                    />
                  )}
                </CardContent>
              </Card>
            </Grid>
          ))}
        </Grid>
      </Dim>
      {newest !== undefined && nowS - newest.t > STALE_S && (
        <Typography variant="body2" color="warning">the history recorder may not be running</Typography>
      )}
      {error !== null && (
        <Typography variant="body2" color="error">{`history unavailable: ${error}`}</Typography>
      )}
    </Stack>
  );
}
