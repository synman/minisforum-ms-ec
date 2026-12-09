"use client";

import { Box, LinearProgress, Tooltip, Typography } from "@mui/material";
import { cssGradient, loadBand, TEXT, type GradientName } from "@/lib/tokens";

type Marker = { at: number; label: string; color?: string };   // `at` in the same unit as value
type Props = {
  label: string;                  // "Blackwell"
  value: number | null;
  max: number | null;             // null or <= min renders a value-only row, no bar
  min?: number;                   // default 0
  valueText: string;              // right-aligned, for example "9 W of 110 W"
  gradient?: GradientName;        // default: loadBand(value / max).gradient
  markers?: Marker[];             // floor, reserve, cap
  dense?: boolean;                // bar 6 px instead of 10 px
};

const clamp = (n: number) => Math.min(Math.max(n, 0), 100);

/** A determinate bar whose gradient spans the whole track. MUI slides a full-width bar left, which shows only the
 *  gradient's far end on a low value; this fill grows from the left instead. With no label the bar is aria-hidden. */
export function GradientBar({ pct, gradient, height, label }: { pct: number; gradient: GradientName; height: number; label?: string }) {
  const p = clamp(pct);
  return (
    <Box sx={{ position: "relative" }} aria-hidden={label === undefined ? true : undefined}>
      <LinearProgress
        variant="determinate" aria-label={label} value={p}
        sx={{ height, "& .MuiLinearProgress-bar": { display: "none" } }}
      />
      <Box
        aria-hidden data-meter-fill=""
        style={{ width: `${p}%`, backgroundSize: p > 0 ? `${10000 / p}% 100%` : "100% 100%" }}
        sx={{ position: "absolute", left: 0, top: 0, height, borderRadius: "999px", backgroundImage: cssGradient(gradient) }}
      />
    </Box>
  );
}

export function GradientMeter({ label, value, max, min = 0, valueText, gradient, markers, dense }: Props) {
  const hasBar = value !== null && max !== null && max > min;
  const g: GradientName = gradient ?? (value !== null && max !== null && max > min ? loadBand(value / max).gradient : "power");
  const barHeight = dense ? 6 : 10;
  const pct = hasBar ? clamp(((value - min) / (max - min)) * 100) : 0;

  return (
    <Box>
      <Box sx={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", gap: 1 }}>
        <Typography variant="body2" color="textSecondary">{label}</Typography>
        <Typography variant="body2" sx={{ fontWeight: 600 }}>{valueText}</Typography>
      </Box>
      {hasBar ? (
        <Box sx={{ position: "relative" }}>
          <GradientBar pct={pct} gradient={g} height={barHeight} label={label} />
          {(markers ?? []).map((m) => (
            <Tooltip key={m.label} title={m.label}>
              <Box
                role="img" aria-label={m.label}
                style={{ left: `${clamp(((m.at - min) / (max - min)) * 100)}%` }}
                sx={{
                  position: "absolute", top: -3, width: 2, height: barHeight + 6, transform: "translateX(-1px)",
                  bgcolor: m.color ?? TEXT.primary,
                }}
              />
            </Tooltip>
          ))}
        </Box>
      ) : null}
      {markers && markers.length > 0 ? (
        <Typography variant="caption" color="textSecondary" component="div">
          {markers.map((m) => m.label).join(" · ")}
        </Typography>
      ) : null}
    </Box>
  );
}
