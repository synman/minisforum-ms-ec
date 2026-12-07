"use client";

import { useId, useState, type KeyboardEvent, type PointerEvent } from "react";
import { Box, Typography } from "@mui/material";
import { nudgePoint, placePoint, type Bounds, type Point } from "@/lib/curve";
import { curveValueAt } from "@/lib/fan-model";
import { COLOR, DIVIDER, SURFACE, TEXT, tint } from "@/lib/tokens";

const W = 560;
const H = 260;
const PAD = 36;

/**
 * An SVG curve. Drag a point, or focus it and use the arrow keys (one step each). Every move goes
 * through placePoint or nudgePoint, so the points it reports always pass curveFault.
 */
export default function CurveEditor({
  label,
  points,
  bounds,
  onChange,
  now,
  unit = " °C",
  floor,
  actual,
  accent = COLOR.cyan,
}: {
  label: string;
  points: Point[];
  bounds: Bounds;
  onChange: (next: Point[]) => void;
  /** The input reading's current value; drawn as a vertical marker when numeric. */
  now?: number | null;
  /** The x-axis unit, shown on the now marker and the end labels. */
  unit?: string;
  /** The actuator floor, on the y scale. */
  floor?: number | null;
  /** The actuator's current value, on the y scale. */
  actual?: number | null;
  accent?: string;
}) {
  const [drag, setDrag] = useState<number | null>(null);
  const gradId = `c${useId().replace(/:/g, "")}`;
  const xs = points.map((p) => p[0]);
  const xLo = Math.floor(Math.min(...xs)) - 5;
  const xHi = Math.ceil(Math.max(...xs)) + 5;
  const yLo = bounds.min;
  const yHi = bounds.max > bounds.min ? bounds.max : bounds.min + 1;
  const px = (x: number) => PAD + ((x - xLo) / (xHi - xLo)) * (W - 2 * PAD);
  const py = (y: number) => H - PAD - ((y - yLo) / (yHi - yLo)) * (H - 2 * PAD);
  const inRange = (y: number | null | undefined): y is number => y != null && Number.isFinite(y) && y >= yLo && y <= yHi;

  const finiteNow = now != null && Number.isFinite(now);
  const opY = finiteNow ? curveValueAt(points, now) : null;
  const onMove = (e: PointerEvent<SVGSVGElement>) => {
    if (drag === null) return;
    const rect = e.currentTarget.getBoundingClientRect();
    const sx = ((e.clientX - rect.left) / rect.width) * W;
    const sy = ((e.clientY - rect.top) / rect.height) * H;
    const x = xLo + ((sx - PAD) / (W - 2 * PAD)) * (xHi - xLo);
    const y = yLo + ((H - PAD - sy) / (H - 2 * PAD)) * (yHi - yLo);
    onChange(placePoint(points, drag, x, y, bounds));
  };

  const onKey = (i: number, e: KeyboardEvent<SVGCircleElement>) => {
    const step: Record<string, [number, number]> = {
      ArrowLeft: [-1, 0],
      ArrowRight: [1, 0],
      ArrowUp: [0, 1],
      ArrowDown: [0, -1],
    };
    const d = step[e.key];
    if (!d) return;
    e.preventDefault();
    onChange(nudgePoint(points, i, d[0], d[1], bounds));
  };

  const area = [
    ...points.map((p) => `${px(p[0])},${py(p[1])}`),
    `${px(points[points.length - 1][0])},${py(yLo)}`,
    `${px(points[0][0])},${py(yLo)}`,
  ].join(" ");
  const gridYs = [0.25, 0.5, 0.75, 1].map((f) => yLo + f * (yHi - yLo));

  return (
    <Box>
      <Typography variant="caption" color="text.secondary">{label}</Typography>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        width="100%"
        style={{ maxWidth: "100%", display: "block", touchAction: "none" }}
        onPointerMove={onMove}
        onPointerUp={() => setDrag(null)}
        onPointerLeave={() => setDrag(null)}
        role="group"
        aria-label={label}
      >
        <defs>
          <linearGradient id={gradId} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={accent} stopOpacity={0.35} />
            <stop offset="100%" stopColor={accent} stopOpacity={0} />
          </linearGradient>
        </defs>
        <style>{`.curve-point:focus-visible { outline: none; stroke: ${TEXT.primary}; }`}</style>
        <rect x={PAD} y={PAD} width={W - 2 * PAD} height={H - 2 * PAD} fill="none" stroke="currentColor" opacity={0.3} />
        {gridYs.map((y) => (
          <line key={y} x1={PAD} x2={W - PAD} y1={py(y)} y2={py(y)} stroke={DIVIDER} strokeDasharray="3 5" />
        ))}
        <polygon points={area} fill={`url(#${gradId})`} />
        <polyline
          fill="none" stroke={accent} strokeWidth={2.5} strokeLinejoin="round"
          points={points.map((p) => `${px(p[0])},${py(p[1])}`).join(" ")}
        />
        {inRange(floor) && (
          <g>
            <line x1={PAD} x2={W - PAD} y1={py(floor)} y2={py(floor)} stroke={COLOR.amber} strokeDasharray="6 4" />
            <text x={W - PAD} y={py(floor) - 4} textAnchor="end" fontSize={11} fill={COLOR.amber}>{`floor ${floor}`}</text>
          </g>
        )}
        {finiteNow && (
          <g>
            <line x1={px(now)} x2={px(now)} y1={PAD} y2={H - PAD} stroke="currentColor" strokeDasharray="4 3" opacity={0.6} />
            <text x={px(now)} y={PAD - 6} textAnchor="middle" fontSize={11} fill="currentColor">{`now ${Math.round(now)}${unit}`}</text>
          </g>
        )}
        {finiteNow && opY !== null && (
          <g>
            <line x1={PAD} x2={px(clampX(now, xLo, xHi))} y1={py(opY)} y2={py(opY)} stroke={COLOR.amber} strokeDasharray="3 4" />
            <circle cx={px(clampX(now, xLo, xHi))} cy={py(opY)} r={10} fill={tint(COLOR.amber, 0.25)} />
            <circle
              cx={px(clampX(now, xLo, xHi))} cy={py(opY)} r={5} fill={COLOR.amber} role="img"
              aria-label={`operating point ${Math.round(now)}${unit}, ${Math.round(opY)}`}
            />
          </g>
        )}
        {inRange(actual) && (opY === null || !finiteNow || Math.abs(actual - opY) >= 2) && (
          <g>
            <line x1={PAD - 6} x2={PAD} y1={py(actual)} y2={py(actual)} stroke={TEXT.primary} strokeWidth={2} />
            <text x={PAD + 4} y={py(actual) - 3} fontSize={11} fill={TEXT.primary}>{`now ${actual}`}</text>
          </g>
        )}
        <text x={PAD - 6} y={PAD + 4} textAnchor="end" fontSize={11} fill={TEXT.secondary}>{String(yHi)}</text>
        <text x={PAD - 6} y={H - PAD} textAnchor="end" fontSize={11} fill={TEXT.secondary}>{String(yLo)}</text>
        <text x={PAD} y={H - 6} fontSize={11} fill="currentColor">{`${xLo}${unit}`}</text>
        <text x={W - PAD} y={H - 6} textAnchor="end" fontSize={11} fill="currentColor">{`${xHi}${unit}`}</text>
        {points.map((p, i) => (
          <circle
            key={i}
            className="curve-point"
            cx={px(p[0])}
            cy={py(p[1])}
            r={7}
            tabIndex={0}
            role="slider"
            aria-label={`point ${i}`}
            aria-valuetext={`${p[0]} degrees, ${p[1]}`}
            fill={SURFACE.paper}
            stroke={accent}
            strokeWidth={2.5}
            style={{ cursor: "grab" }}
            onPointerDown={(e) => {
              e.currentTarget.setPointerCapture?.(e.pointerId);
              setDrag(i);
            }}
            onKeyDown={(e) => onKey(i, e)}
          />
        ))}
      </svg>
    </Box>
  );
}

function clampX(x: number, lo: number, hi: number): number {
  return Math.min(Math.max(x, lo), hi);
}
