"use client";

import { useId } from "react";
import { Box, Stack, Typography } from "@mui/material";
import { ChartsReferenceLine } from "@mui/x-charts/ChartsReferenceLine";
import { LineChart } from "@mui/x-charts/LineChart";
import { DASH } from "@/lib/board-model";
import { fmtInt } from "@/lib/format";
import { DIVIDER, TEXT } from "@/lib/tokens";
import { seriesOf, type HistoryRow } from "./useHistory";
import { EmptyState } from "./states";

type SeriesSpec = { key: string; label: string; color: string; scale?: (v: number) => number };
type RefLine = { y: number; label: string; color: string };
type AxisItem = { axisId: string | number; dataIndex: number };
type Props = {
  title: string;
  unit: string;
  rows: HistoryRow[];
  series: SeriesSpec[];
  startS: number;
  endS: number;
  yMin?: number;
  yMax?: number;
  refLines?: RefLine[];
  stacked?: boolean;
  height?: number;
  highlighted?: AxisItem[];
  onHighlight?: (items: AxisItem[]) => void;
};

const HHMM = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });

/** A multi-series history chart with a custom legend (last, min and max per series) and optional reference lines. */
export function TimeSeriesChart({ title, unit, rows, series, startS, endS, yMin, yMax, refLines, stacked = false, height = 240, highlighted, onHighlight }: Props) {
  const id = `g${useId().replace(/:/g, "")}`;
  return (
    <Box>
      <Typography variant="subtitle2">{title}</Typography>
      <Stack direction="row" spacing={2} useFlexGap sx={{ flexWrap: "wrap", my: 1 }}>
        {series.map((s) => {
          const finite = seriesOf(rows, s.key).filter((v): v is number => v !== null).map((v) => (s.scale ? s.scale(v) : v));
          const last = finite.length === 0 ? null : finite[finite.length - 1];
          return (
            <Stack key={s.key} data-testid="legend-item" direction="row" spacing={0.75} sx={{ alignItems: "center" }}>
              <Box sx={{ width: 10, height: 10, borderRadius: "50%", bgcolor: s.color }} />
              <Typography variant="caption" sx={{ color: TEXT.primary }}>{s.label}</Typography>
              <Typography variant="caption" sx={{ fontWeight: 600 }}>{last === null ? DASH : `${fmtInt(last)}${unit}`}</Typography>
              {last !== null && (
                <Typography variant="caption" color="textSecondary">{`${fmtInt(Math.min(...finite))}–${fmtInt(Math.max(...finite))}`}</Typography>
              )}
            </Stack>
          );
        })}
      </Stack>
      {rows.length === 0 ? (
        <EmptyState text="no rows in this window" height={height} />
      ) : (
        <LineChart
          height={height} skipAnimation hideLegend grid={{ horizontal: true }}
          margin={{ left: 8, right: 16, top: 12, bottom: 8 }}
          xAxis={[{
            id: "t", scaleType: "time", data: rows.map((r) => r.t * 1000), min: startS * 1000, max: endS * 1000, tickNumber: 6,
            valueFormatter: (ms: number) => HHMM.format(new Date(ms)),
          }]}
          yAxis={[{ min: yMin, max: yMax, width: 48, valueFormatter: (v: number) => fmtInt(v) }]}
          series={series.map((s) => ({
            id: s.key, label: s.label, color: s.color, area: true, showMark: false, curve: "monotoneX", connectNulls: false,
            stack: stacked ? "total" : undefined,
            data: seriesOf(rows, s.key).map((v) => (v === null ? null : s.scale ? s.scale(v) : v)),
            valueFormatter: (v: number | null) => (v === null ? DASH : `${fmtInt(v)}${unit}`),
          }))}
          highlightedAxis={highlighted} onHighlightedAxisChange={onHighlight}
          sx={{
            ...Object.fromEntries(series.map((s, i) => [`& .MuiLineChart-area[data-series="${s.key}"]`, { fill: `url(#${id}-${i})` }])),
            "& .MuiLineChart-line": { strokeWidth: 2 },
            "& .MuiChartsAxis-line, & .MuiChartsAxis-tick": { stroke: DIVIDER },
            "& .MuiChartsAxis-tickLabel": { fill: TEXT.secondary, fontSize: 11 },
            "& .MuiChartsGrid-line": { stroke: DIVIDER, strokeDasharray: "3 5" },
          }}
        >
          <defs>
            {series.map((s, i) => (
              <linearGradient key={s.key} id={`${id}-${i}`} x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={s.color} stopOpacity={stacked ? 0.55 : 0.38} />
                <stop offset="100%" stopColor={s.color} stopOpacity={stacked ? 0.18 : 0.02} />
              </linearGradient>
            ))}
          </defs>
          {(refLines ?? []).map((l) => (
            <ChartsReferenceLine
              key={l.label} y={l.y} label={l.label} labelAlign="end"
              lineStyle={{ stroke: l.color, strokeDasharray: "6 4", strokeWidth: 1.5 }} labelStyle={{ fill: l.color, fontSize: 11 }}
            />
          ))}
        </LineChart>
      )}
    </Box>
  );
}
