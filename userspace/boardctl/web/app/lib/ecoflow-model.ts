// EcoFlow page view-model. Every accessor takes unknown input and never throws.
import { actuatorRows, asObject, finiteNumber, type ActuatorRow } from "./board-model";

export type EcoflowView = {
  soc: number | null;
  inputW: number | null;
  outputW: number | null;
  acInW: number | null;
  solarInW: number | null;
  reserve: number | null;
  minDischarge: number | null;
  maxCharge: number | null;
  dischargeMin: number | null;
  ageS: number | null;
  flags: { label: string; on: boolean }[];
  groups: { title: string; rows: ActuatorRow[] }[];
};

const FLAGS: readonly [string, string][] = [
  ["online", "ecoflow/online"],
  ["AC output", "ecoflow/ac_output_enabled"],
  ["DC output", "ecoflow/dc_output_enabled"],
  ["car output", "ecoflow/car_output_enabled"],
  ["X-Boost", "ecoflow/xboost"],
  ["quiet mode", "ecoflow/quiet_mode"],
  ["backup reserve", "ecoflow/backup_reserve_enabled"],
];

const TITLES = ["Charge limits", "Timeouts", "Switches", "Other"] as const;

/** First match wins, in TITLES order. */
function groupOf(a: ActuatorRow): string {
  if (/_soc$|charge_w|charge_watts|current_ma/.test(a.key)) return "Charge limits";
  if (/timeout/.test(a.key)) return "Timeouts";
  if (a.min === 0 && a.max !== null && a.max <= 1) return "Switches";
  return "Other";
}

export function ecoflowView(list: unknown, status: unknown): EcoflowView {
  const readings = asObject(asObject(list).readings);
  const n = (k: string) => finiteNumber(readings[k]);
  const ecoflow = actuatorRows(list, status).filter((a) => a.key.startsWith("ecoflow/"));
  return {
    soc: n("ecoflow/soc_percent"),
    inputW: n("ecoflow/input_watts"),
    outputW: n("ecoflow/output_watts"),
    acInW: n("ecoflow/ac_input_watts"),
    solarInW: n("ecoflow/solar_input_watts"),
    reserve: n("ecoflow/backup_reserve_soc"),
    minDischarge: n("ecoflow/min_discharge_soc"),
    maxCharge: n("ecoflow/max_charge_soc"),
    dischargeMin: n("ecoflow/discharge_remaining_minutes"),
    ageS: n("ecoflow/age_s"),
    flags: FLAGS.flatMap(([label, key]) => {
      const v = n(key);
      return v === null ? [] : [{ label, on: v === 1 }];
    }),
    groups: TITLES
      .map((title) => ({ title, rows: ecoflow.filter((a) => groupOf(a) === title) }))
      .filter((g) => g.rows.length > 0),
  };
}
