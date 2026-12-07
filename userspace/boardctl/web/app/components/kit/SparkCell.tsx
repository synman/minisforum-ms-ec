"use client";

import { useId } from "react";
import { Box } from "@mui/material";
import { SparkLineChart } from "@mui/x-charts/SparkLineChart";

type Props = {
  data: (number | null)[];
  color: string;
  height?: number;
  width?: number | string;
  label?: string;
  min?: number;
  max?: number;
};

/** A sparkline of one history series. Gaps close, because a sparkline has no time axis. */
export function SparkCell({ data, color, height = 32, width, label, min, max }: Props) {
  const id = `g${useId().replace(/:/g, "")}`;
  const finite = data.filter((v): v is number => v !== null && Number.isFinite(v));
  if (finite.length < 2) return <Box sx={{ height }} aria-hidden />;
  return (
    <Box role="img" aria-label={label ?? "history"} sx={{ width: width ?? "100%", height }}>
      <SparkLineChart
        data={finite} height={height} color={color} area curve="monotoneX" showHighlight showTooltip
        yAxis={{ min, max }} margin={2}
        sx={{ "& .MuiAreaElement-root": { fill: `url(#${id})` }, "& .MuiLineElement-root": { strokeWidth: 1.6 } }}
      >
        <defs>
          <linearGradient id={id} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={color} stopOpacity={0.45} />
            <stop offset="100%" stopColor={color} stopOpacity={0} />
          </linearGradient>
        </defs>
      </SparkLineChart>
    </Box>
  );
}
