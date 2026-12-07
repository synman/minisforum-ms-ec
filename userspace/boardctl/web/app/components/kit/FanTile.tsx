"use client";

import { Box, Card, CardContent, Stack, Typography } from "@mui/material";
import { DASH, INPUT_LABELS } from "@/lib/board-model";
import type { FanView } from "@/lib/fan-model";
import { fmtC, fmtInt } from "@/lib/format";
import { COLOR, DIVIDER } from "@/lib/tokens";
import { ArcGauge } from "@/components/kit/ArcGauge";
import { DriverChip } from "@/components/kit/chips";
import { FanGlyph } from "@/components/kit/FanGlyph";
import { GradientMeter } from "@/components/kit/GradientMeter";
import { SparkCell } from "@/components/kit/SparkCell";

type Props = { fan: FanView; spark?: (number | null)[]; dense?: boolean };

function floorMarkers(fan: FanView) {
  return fan.floorPct === null ? [] : [{ at: fan.floorPct, label: `floor ${fan.floorPct}%`, color: COLOR.amber }];
}

/** A fan: its duty, speed, driver and recent history. `dense` is the one-row form the Overview uses. */
export function FanTile({ fan, spark, dense = false }: Props) {
  if (dense) {
    return (
      <Stack direction="row" spacing={1.5} sx={{ height: 44, alignItems: "center", borderBottom: `1px solid ${DIVIDER}` }}>
        <FanGlyph speedPct={fan.speedPct} stopped={fan.hasRpm && fan.rpm === 0} color={fan.color} size={18} />
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <GradientMeter dense label={fan.name} value={fan.speedPct} max={100} valueText="" gradient="fan" markers={floorMarkers(fan)} />
        </Box>
        <Typography variant="body2" data-testid="fan-speed" sx={{ width: 96, textAlign: "right", fontWeight: 600 }}>{fan.speedText}</Typography>
        <DriverChip driver={fan.driver} />
      </Stack>
    );
  }

  const curve = fan.curve;
  const curveNow = curve === null || curve.inputValue === null ? null : /temp/.test(curve.input) ? fmtC(curve.inputValue) : fmtInt(curve.inputValue);
  return (
    <Card role="group" aria-label={fan.name} sx={{ height: "100%" }}>
      <CardContent>
        <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
          <FanGlyph speedPct={fan.speedPct} stopped={fan.hasRpm && fan.rpm === 0} color={fan.color} />
          <Typography variant="subtitle2">{fan.name}</Typography>
          <Box sx={{ flex: 1 }} />
          <DriverChip driver={fan.driver} />
        </Stack>
        <Stack direction="row" spacing={2} sx={{ mt: 1, alignItems: "center" }}>
          <ArcGauge
            value={fan.speedPct} max={100} gradient="fan" size={116} label={`${fan.name} speed`}
            text={fan.speedPct === null ? "" : `${fan.speedPct}%`}
          />
          <Stack>
            <Typography variant="h5" data-testid="fan-speed">{fan.speedText}</Typography>
            <Typography variant="caption" color="text.secondary" data-testid="fan-sub">{fan.subText}</Typography>
          </Stack>
        </Stack>
        <Box sx={{ mt: 1 }}>
          <GradientMeter
            dense label="duty" value={fan.speedPct} max={100} gradient="fan"
            valueText={fan.speedPct === null ? DASH : `${fan.speedPct}%`} markers={floorMarkers(fan)}
          />
        </Box>
        {curve !== null && (
          <Typography variant="caption" color="text.secondary" component="div">
            {`${INPUT_LABELS[curve.input] ?? curve.input} ${curveNow ?? DASH} → target ${curve.target ?? DASH}`}
          </Typography>
        )}
        <SparkCell data={spark ?? []} color={fan.color} height={36} label={`${fan.name} history`} />
      </CardContent>
    </Card>
  );
}
