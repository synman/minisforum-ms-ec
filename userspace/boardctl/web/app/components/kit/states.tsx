"use client";

import type { ReactNode } from "react";
import { Box, Chip, Skeleton, Typography } from "@mui/material";
import { DIVIDER } from "@/lib/tokens";

export function EmptyState({ text, height = 120 }: { text: string; height?: number }) {
  return (
    <Box sx={{
      height, display: "flex", alignItems: "center", justifyContent: "center",
      border: `1px dashed ${DIVIDER}`, borderRadius: "10px",
    }}>
      <Typography variant="body2" color="text.secondary">{text}</Typography>
    </Box>
  );
}

export function LoadingBlock({ height = 120 }: { height?: number }) {
  return <Skeleton variant="rounded" height={height} aria-label="loading" />;
}

export function StaleChip({ show }: { show: boolean }) {
  return show ? <Chip size="small" color="warning" label="stale" /> : null;
}

export function Dim({ when, children }: { when: boolean; children: ReactNode }) {
  return <Box sx={{ opacity: when ? 0.55 : 1, transition: "opacity 200ms" }}>{children}</Box>;
}
