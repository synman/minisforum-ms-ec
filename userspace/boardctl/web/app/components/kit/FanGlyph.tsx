"use client";

import { Box } from "@mui/material";
import { keyframes } from "@mui/material/styles";
import { SURFACE, tint } from "@/lib/tokens";

const spin = keyframes`from { transform: rotate(0deg); } to { transform: rotate(360deg); }`;

type Props = { speedPct: number | null; stopped?: boolean; color: string; size?: number };

/** A fan blade that spins faster as its duty rises: still at 0 or unknown, 0.4 s a turn at full duty. */
export function FanGlyph({ speedPct, stopped = false, color, size = 20 }: Props) {
  const seconds = speedPct === null || speedPct <= 0 || stopped ? null : Math.max(0.4, 2.4 - 2 * (speedPct / 100));
  return (
    <Box component="svg" viewBox="0 0 24 24" aria-hidden sx={{ width: size, height: size, flex: "none" }}>
      <circle cx="12" cy="12" r="11" fill="none" stroke={tint(color, 0.35)} strokeWidth="1" />
      <Box
        component="g"
        data-spinning={seconds === null ? "false" : "true"}
        data-seconds={seconds === null ? undefined : seconds.toFixed(2)}
        sx={{
          transformOrigin: "12px 12px",
          animation: seconds === null ? "none" : `${spin} ${seconds}s linear infinite`,
          "@media (prefers-reduced-motion: reduce)": { animation: "none" },
        }}
      >
        <path
          d="M12 12c0-4 2-7 5-7 1 3-1 6-5 7zM12 12c4 0 7 2 7 5-3 1-6-1-7-5zM12 12c0 4-2 7-5 7-1-3 1-6 5-7zM12 12c-4 0-7-2-7-5 3-1 6 1 7 5z"
          fill={color}
        />
      </Box>
      <circle cx="12" cy="12" r="1.8" fill={SURFACE.paper} />
    </Box>
  );
}
