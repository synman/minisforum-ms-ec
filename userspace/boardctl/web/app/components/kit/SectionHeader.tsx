"use client";

import type { ReactNode } from "react";
import { Box, Typography } from "@mui/material";
import { COLOR } from "@/lib/tokens";

type Props = {
  title: string;
  subtitle?: string;
  icon?: ReactNode;
  action?: ReactNode;
  accent?: string;
  variant?: "page" | "section";
};

export function SectionHeader({ title, subtitle, icon, action, accent = COLOR.cyan, variant = "section" }: Props) {
  const page = variant === "page";
  return (
    <Box sx={{ display: "flex", alignItems: "center", gap: 1, mb: page ? 2 : 1.5 }}>
      <Box sx={{ width: 3, height: page ? 22 : 16, borderRadius: "2px", bgcolor: accent }} />
      {icon ? <Box sx={{ color: accent, display: "flex", "& > svg": { fontSize: 18 } }}>{icon}</Box> : null}
      <Typography variant={page ? "h6" : "subtitle2"} component={page ? "h2" : "h3"}>{title}</Typography>
      {subtitle ? <Typography variant="caption" color="text.secondary">{subtitle}</Typography> : null}
      <Box sx={{ flex: 1 }} />
      {action}
    </Box>
  );
}
