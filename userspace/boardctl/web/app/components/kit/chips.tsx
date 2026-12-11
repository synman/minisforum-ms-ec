"use client";

import { Box, Chip, Tooltip } from "@mui/material";
import { DASH } from "@/lib/board-model";
import { fmtC, fmtSigned } from "@/lib/format";
import { COLOR, tempBand, tint } from "@/lib/tokens";

/** Structural type, so this file compiles before the fan model exports FanDriver (P3). */
type DriverLike = { kind: string; label: string; input: string | null };

export function TempChip({ c, label }: { c: number | null; label?: string }) {
  const text = label ? `${label} ${fmtC(c)}` : fmtC(c);
  if (c === null || !Number.isFinite(c)) return <Chip size="small" label={text} />;
  const { band, color } = tempBand(c);
  return (
    <Chip
      size="small" label={text} data-band={band}
      sx={{ backgroundColor: tint(color, 0.16), color, border: `1px solid ${tint(color, 0.4)}` }}
    />
  );
}

export function SignedChip({ label, value, unit }: { label: string; value: number | null; unit: string }) {
  const color = value !== null && value > 0 ? COLOR.cyan : value !== null && value < 0 ? COLOR.amber : undefined;
  return (
    <Chip
      size="small" variant="outlined" label={`${label} ${fmtSigned(value, unit)}`}
      sx={color ? { color, borderColor: tint(color, 0.4) } : undefined}
    />
  );
}

const SUCCESS = ["running", "on", "ok", "enforcing"];
const DEFAULT = ["off", "skipped", "absent", "none", DASH];
const ERROR = ["faulted", "tripped"];
const WARNING = ["retry", "stale", "pending"];

function stateColor(state: string): "default" | "success" | "error" | "warning" | "info" {
  if (SUCCESS.includes(state)) return "success";
  if (DEFAULT.includes(state)) return "default";
  if (ERROR.includes(state)) return "error";
  if (WARNING.includes(state) || state.startsWith("retry")) return "warning";
  return "info";
}

export function StatePill({ state }: { state: string }) {
  return (
    <Chip
      size="small" variant="filled" color={stateColor(state)} label={state}
      icon={<Box component="span" sx={{ width: 6, height: 6, borderRadius: "50%", bgcolor: "currentColor", ml: "8px !important" }} />}
    />
  );
}

export function DriverChip({ driver }: { driver: DriverLike }) {
  const color =
    driver.kind === "policy" ? "primary"
    : driver.kind === "boardctl" ? "primary"
    : driver.kind === "manual" ? "warning"
    : driver.kind === "other" || driver.kind === "outside" ? "info"
    : "default";
  const tip =
    driver.kind === "policy" ? `curve input ${driver.input}`
    : driver.kind === "bios" ? "No request: the BIOS drives this fan"
    : driver.kind === "boardctl" ? "boardctl claims this fan; with no request its plugin's default drives it"
    : driver.kind === "outside" ? `Driven by ${driver.label.replace("outside boardctl: ", "")}, outside boardctl`
    : driver.kind === "unclaimed" ? "No request and not claimed"
    : driver.label;
  return (
    <Tooltip title={tip}>
      <Chip size="small" variant="filled" color={color} label={driver.label} />
    </Tooltip>
  );
}
