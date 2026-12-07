"use client";

import type { ReactNode } from "react";
import { Box, Card, CardContent, Stack, Typography } from "@mui/material";
import type { GradientName } from "@/lib/tokens";
import { ArcGauge } from "./ArcGauge";
import { SparkCell } from "./SparkCell";

type Props = {
  label: string;
  value: string;
  caption: string;
  accent: string;
  gauge?: { value: number | null; max: number; gradient: GradientName } | null;
  spark?: (number | null)[];
  icon?: ReactNode;
};

/** One headline reading: value, caption, an arc gauge against its limit, and optional history. */
export function StatCard({ label, value, caption, accent, gauge, spark, icon }: Props) {
  return (
    <Card role="group" aria-label={label} sx={{ height: "100%", position: "relative", overflow: "hidden" }}>
      <Box sx={{ position: "absolute", top: 0, left: 0, right: 0, height: 3, background: `linear-gradient(90deg, ${accent}, transparent)` }} />
      <CardContent>
        <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
          <Stack sx={{ flex: 1, minWidth: 0 }}>
            <Typography variant="overline" color="text.secondary">{icon}{label}</Typography>
            <Typography variant="h4" data-testid="stat-value">{value}</Typography>
            <Typography variant="caption" color="text.secondary" data-testid="stat-caption">{caption}</Typography>
          </Stack>
          {gauge && gauge.value !== null && (
            <ArcGauge size={112} value={gauge.value} max={gauge.max} gradient={gauge.gradient} text="" label={label} />
          )}
        </Stack>
        {spark && <SparkCell data={spark} color={accent} height={36} label={`${label} history`} />}
      </CardContent>
    </Card>
  );
}
