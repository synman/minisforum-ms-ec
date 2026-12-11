import { DASH, FAN_ROWS, asObject, fanDriver, fanUi, finiteNumber, policyCurveOf, text, type FanDriver } from "@/lib/board-model";
import { fmtInt, fmtPct, fmtRpm } from "@/lib/format";
import { ENTITY } from "@/lib/tokens";

export type FanView = {
  id: string;
  name: string;
  color: string;
  dutyKey: string;
  rpmKey: string | null;
  rpm: number | null;
  rpmMin: number | null;
  rpmMax: number | null;
  hasRpm: boolean;
  dutyRaw: number | null;
  dutyMax: number;
  speedPct: number | null;
  floorPct: number | null;
  minPct: number | null;
  speedText: string;
  subText: string;
  driver: FanDriver;
  curve: { input: string; inputValue: number | null; target: number | null } | null;
};

const COLOR_BY_NAME: Record<string, string> = {
  "CPU Fan": ENTITY.cpu,
  "SYS Fan 1": ENTITY.sys1,
  "SYS Fan 2": ENTITY.sys2,
  PCIE: ENTITY.pcie,
  B70: ENTITY.b70,
  Blackwell: ENTITY.blackwell,
  Ada: ENTITY.ada,
};

/** A duty on the whole-percent scale of its full range, clamped to 0..100. */
function toPct(v: number | null, dutyMax: number): number | null {
  if (v === null) return null;
  return Math.min(100, Math.max(0, Math.round((v * 100) / dutyMax)));
}

/** The curve's y at x, linear between the two neighbouring points and flat beyond either end. */
export function curveValueAt(points: [number, number][], x: number): number | null {
  if (points.length === 0) return null;
  if (x <= points[0][0]) return points[0][1];
  for (let i = 1; i < points.length; i++) {
    const [x1, y1] = points[i - 1];
    const [x2, y2] = points[i];
    if (x <= x2) return y1 + ((x - x1) * (y2 - y1)) / (x2 - x1);
  }
  return points[points.length - 1][1];
}

/** The rpm range text, or "" when neither bound is known. */
function rpmRangeText(min: number | null, max: number | null): string {
  if (min !== null && max !== null) return ` · range ${fmtInt(min)}–${fmtInt(max)} rpm`;
  if (max !== null) return ` · max ${fmtInt(max)} rpm`;
  if (min !== null) return ` · min ${fmtInt(min)} rpm`;
  return "";
}

/** One view per FAN_ROWS fan, in that order, minus the fans status.clients.ui hides. keepHidden keeps them: a GPU
 *  card always shows its own fan, so hiding a fan only takes it out of the fan lists. */
export function fanViews(list: unknown, status: unknown, keepHidden = false): FanView[] {
  const readings = asObject(asObject(list).readings);
  const actuators = asObject(asObject(list).actuators);
  const { hidden, rpmRange } = fanUi(status);
  return FAN_ROWS.filter((f) => keepHidden || !hidden.has(f.pwm)).map((f) => {
    const a = asObject(actuators[f.pwm]);
    const dutyMax = (text(a.unit) ?? f.unit) === "pct" ? 100 : 255;
    const dutyRaw = finiteNumber(readings[f.pwm]) ?? finiteNumber(a.value);
    const speedPct = toPct(dutyRaw, dutyMax);
    const rpm = f.rpm === null ? null : finiteNumber(readings[f.rpm]);
    const speedText = rpm !== null ? fmtRpm(rpm) : speedPct !== null ? fmtPct(speedPct) : DASH;
    const range = rpmRange[f.pwm];
    const rpmMin = range?.min ?? null;
    const rpmMax = range?.max ?? (f.rpmMax === null ? null : finiteNumber(readings[f.rpmMax]));
    let subText = DASH;
    if (rpm !== null && dutyRaw !== null) {
      subText = f.unit === "pct" ? `${speedPct}% duty` : `${speedPct}% duty · ${dutyRaw} of ${dutyMax}`;
    } else if (rpm !== null) subText = "duty —";
    else if (f.rpm === null && dutyRaw !== null) subText = `no tachometer · duty ${speedPct}%`;
    else if (dutyRaw !== null) subText = `rpm not read · duty ${speedPct}%`;
    if (subText !== DASH) subText += rpmRangeText(rpmMin, rpmMax);

    const pc = policyCurveOf(status, f.pwm);
    let curve: FanView["curve"] = null;
    if (pc !== null) {
      const inputValue = finiteNumber(readings[pc.input]);
      const target = inputValue === null ? null : curveValueAt(pc.points, inputValue);
      curve = { input: pc.input, inputValue, target: target === null ? null : Math.round(target) };
    }

    return {
      id: f.pwm,
      name: f.name,
      color: COLOR_BY_NAME[f.name],
      dutyKey: f.pwm,
      rpmKey: f.rpm,
      rpm,
      rpmMin,
      rpmMax,
      hasRpm: f.rpm !== null,
      dutyRaw,
      dutyMax,
      speedPct,
      floorPct: toPct(finiteNumber(a.floor), dutyMax),
      minPct: toPct(finiteNumber(a.min), dutyMax),
      speedText,
      subText,
      driver: fanDriver(status, f.pwm),
      curve,
    };
  });
}
