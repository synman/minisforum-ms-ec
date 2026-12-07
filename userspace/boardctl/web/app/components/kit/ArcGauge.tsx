"use client";

import { useId } from "react";
import { Box, Typography } from "@mui/material";
import { Gauge } from "@mui/x-charts/Gauge";
import { DASH } from "@/lib/board-model";
import { GRADIENT, SURFACE, TEXT, type GradientName } from "@/lib/tokens";

type Props = {
  value: number | null;           // null renders the empty state
  max: number;                    // must be > 0, else the empty state
  min?: number;                   // default 0
  gradient: GradientName;
  text: string;                   // centre text, already formatted, for example "37 W"
  label: string;                  // aria-label, for example "Board draw"
  size?: number;                  // default 148
};

export function ArcGauge({ value, max, min = 0, gradient, text, label, size = 148 }: Props) {
  const id = `g${useId().replace(/:/g, "")}`;
  const height = Math.round(size * 0.82);

  if (value === null || max <= min) {
    return (
      <Box sx={{ width: size, height, display: "flex", alignItems: "center", justifyContent: "center" }}>
        <Typography variant="h5" color="text.disabled">{DASH}</Typography>
      </Box>
    );
  }

  return (
    <Gauge
      aria-label={label}
      value={Math.min(Math.max(value, min), max)} valueMin={min} valueMax={max}
      startAngle={-120} endAngle={120} innerRadius="78%" outerRadius="100%" cornerRadius="50%"
      width={size} height={height}
      text={() => text}
      sx={{
        "& .MuiGauge-valueArc": { fill: `url(#${id})` },
        "& .MuiGauge-referenceArc": { fill: SURFACE.track },
        "& .MuiGauge-valueText text": { fill: TEXT.primary, fontSize: Math.round(size * 0.15), fontWeight: 600 },
      }}
    >
      <defs>
        <linearGradient id={id} gradientUnits="userSpaceOnUse" x1={0} y1={0} x2={size} y2={0}>
          {GRADIENT[gradient].map(([o, c]) => <stop key={o} offset={`${o}%`} stopColor={c} />)}
        </linearGradient>
      </defs>
    </Gauge>
  );
}
