"use client";

import type { ReactNode } from "react";
import { CssBaseline, ThemeProvider } from "@mui/material";
import { theme } from "./theme";

export default function Providers({ children }: { children: ReactNode }) {
  return (
    <ThemeProvider theme={theme} defaultMode="system" modeStorageKey="boardctl.theme.mode" disableTransitionOnChange>
      <CssBaseline />
      {children}
    </ThemeProvider>
  );
}
