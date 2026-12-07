"use client";

import { useMemo, type ReactNode } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { AppBar, Box, Button, Chip, Drawer, List, ListItemButton, ListItemText, Stack, Toolbar, Typography } from "@mui/material";
import { DASH, statusChips } from "@/lib/board-model";
import { usePoll } from "./usePoll";

// slug "" is the Overview at "/"; every other entry is served by app/[view]/page.tsx.
export const NAV = [
  { slug: "", label: "Overview" },
  { slug: "power", label: "Power budget" },
  { slug: "fans", label: "Fans and curves" },
  { slug: "gpus", label: "GPUs" },
  { slug: "cpu", label: "CPU" },
  { slug: "ecoflow", label: "EcoFlow" },
  { slug: "plugins", label: "Plugins" },
  { slug: "journal", label: "Journal" },
  { slug: "history", label: "History" },
  { slug: "alerts", label: "Alerts" },
  { slug: "config", label: "Config" },
];

export default function Frame({ user, active, children }: { user: string; active: string; children: ReactNode }) {
  const router = useRouter();
  const status = usePoll("/api/board/status");
  const chips = useMemo(() => statusChips(status.data), [status.data]);
  const now = new Date().toLocaleTimeString("en-US", { timeZone: "America/New_York", hour: "numeric", minute: "2-digit" });
  const signOut = async () => {
    await fetch("/api/auth/logout", { method: "POST" });
    router.replace("/signin");
  };
  return (
    <Box sx={{ display: "flex", minHeight: "100vh" }}>
      <AppBar position="fixed" color="inherit" elevation={0} sx={{ zIndex: (t) => t.zIndex.drawer + 1 }}>
        <Toolbar variant="dense">
          <Typography variant="subtitle1" sx={{ flex: 1 }}>Board Center</Typography>
          <Stack direction="row" spacing={1} sx={{ mr: 2, alignItems: "center" }}>
            <Chip size="small" color="success" label={`running ${chips.pluginsRunning}/${chips.pluginsTotal}`} />
            {chips.pluginsFaulted > 0 && <Chip size="small" color="error" label={`faulted ${chips.pluginsFaulted}`} />}
            <Chip size="small" label={`budget ${chips.budgetW ?? DASH} W ${chips.budgetState}`} />
            <Chip size="small" label={`policy ${chips.policy ? "on" : "off"}`} />
            <Chip size="small" label={`drift ${chips.drift}`} />
            <Chip size="small" color={chips.tripped ? "error" : "default"} label={chips.tripped ?? "no trip"} />
            {status.stale && <Chip size="small" color="warning" label="stale" />}
            <Typography variant="caption" color="text.secondary">{chips.commit === null ? DASH : chips.commit.slice(0, 7)} · {now} ET</Typography>
          </Stack>
          <Typography variant="body2" sx={{ mr: 2 }}>{user}</Typography>
          <Button size="small" onClick={signOut}>Sign out</Button>
        </Toolbar>
      </AppBar>
      <Drawer variant="permanent" sx={{ width: 180, "& .MuiDrawer-paper": { width: 180, mt: "48px" } }}>
        <List dense>
          {NAV.map((item) => (
            <ListItemButton
              key={item.label}
              component={Link}
              href={item.slug === "" ? "/" : `/${item.slug}`}
              selected={item.slug === active}
            >
              <ListItemText primary={item.label} />
            </ListItemButton>
          ))}
        </List>
      </Drawer>
      <Box component="main" sx={{ flex: 1, p: 2, mt: "48px", ml: "180px" }}>{children}</Box>
    </Box>
  );
}
