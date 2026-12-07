"use client";

import { useState, type KeyboardEvent, type PointerEvent } from "react";
import { Box, Typography } from "@mui/material";
import { nudgePoint, placePoint, type Bounds, type Point } from "@/lib/curve";

const W = 360;
const H = 200;
const PAD = 28;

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
}: {
  label: string;
  points: Point[];
  bounds: Bounds;
  onChange: (next: Point[]) => void;
  /** The input reading's current value; drawn as a vertical marker when numeric. */
  now?: number | null;
}) {
  const [drag, setDrag] = useState<number | null>(null);
  const xs = points.map((p) => p[0]);
  const xLo = Math.floor(Math.min(...xs)) - 5;
  const xHi = Math.ceil(Math.max(...xs)) + 5;
  const yLo = bounds.min;
  const yHi = bounds.max > bounds.min ? bounds.max : bounds.min + 1;
  const px = (x: number) => PAD + ((x - xLo) / (xHi - xLo)) * (W - 2 * PAD);
  const py = (y: number) => H - PAD - ((y - yLo) / (yHi - yLo)) * (H - 2 * PAD);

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

  return (
    <Box>
      <Typography variant="caption" color="text.secondary">{label}</Typography>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        width="100%"
        style={{ maxWidth: W, display: "block", touchAction: "none" }}
        onPointerMove={onMove}
        onPointerUp={() => setDrag(null)}
        onPointerLeave={() => setDrag(null)}
        role="group"
        aria-label={label}
      >
        <rect x={PAD} y={PAD} width={W - 2 * PAD} height={H - 2 * PAD} fill="none" stroke="currentColor" opacity={0.3} />
        <polyline fill="none" stroke="currentColor" strokeWidth={2} points={points.map((p) => `${px(p[0])},${py(p[1])}`).join(" ")} />
        {now != null && Number.isFinite(now) && (
          <g>
            <line x1={px(now)} x2={px(now)} y1={PAD} y2={H - PAD} stroke="currentColor" strokeDasharray="4 3" opacity={0.6} />
            <text x={px(now)} y={PAD - 6} textAnchor="middle" fontSize={11} fill="currentColor">{`now ${Math.round(now)} °C`}</text>
          </g>
        )}
        <text x={PAD} y={H - 6} fontSize={11} fill="currentColor">{`${xLo} °C`}</text>
        <text x={W - PAD} y={H - 6} textAnchor="end" fontSize={11} fill="currentColor">{`${xHi} °C`}</text>
        {points.map((p, i) => (
          <circle
            key={i}
            cx={px(p[0])}
            cy={py(p[1])}
            r={6}
            tabIndex={0}
            role="slider"
            aria-label={`point ${i}`}
            aria-valuetext={`${p[0]} degrees, ${p[1]}`}
            fill="currentColor"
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
