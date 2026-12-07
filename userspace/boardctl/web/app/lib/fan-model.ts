import { DASH, FAN_ROWS, asObject, fanDriver, finiteNumber, policyCurveOf, text, type FanDriver } from "@/lib/board-model";
import { fmtPct, fmtRpm } from "@/lib/format";
import { ENTITY } from "@/lib/tokens";

export type FanView = {
  id: string;
  name: string;
  color: string;
  dutyKey: string;
  rpmKey: string | null;
  rpm: number | null;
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

/** One view per FAN_ROWS fan, in that order. */
export function fanViews(list: unknown, status: unknown): FanView[] {
  const readings = asObject(asObject(list).readings);
  const actuators = asObject(asObject(list).actuators);
  return FAN_ROWS.map((f) => {
    const a = asObject(actuators[f.pwm]);
    const dutyMax = (text(a.unit) ?? f.unit) === "pct" ? 100 : 255;
    const dutyRaw = finiteNumber(readings[f.pwm]) ?? finiteNumber(a.value);
    const speedPct = toPct(dutyRaw, dutyMax);
    const rpm = f.rpm === null ? null : finiteNumber(readings[f.rpm]);
    const speedText = rpm !== null ? fmtRpm(rpm) : speedPct !== null ? fmtPct(speedPct) : DASH;
    let subText = DASH;
    if (rpm !== null && dutyRaw !== null) subText = `${speedPct}% duty · ${dutyRaw} of ${dutyMax}`;
    else if (rpm !== null) subText = "duty —";
    else if (dutyRaw !== null) subText = `no tachometer · duty ${speedPct}%`;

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
