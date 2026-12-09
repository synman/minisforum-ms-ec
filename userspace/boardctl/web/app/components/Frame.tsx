"use client";

import { useEffect, useMemo, useState, type ReactNode } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { AppBar, Box, Button, Chip, Drawer, IconButton, List, ListItemButton, ListItemIcon, ListItemText, Stack, Toolbar, Tooltip, Typography } from "@mui/material";
import { keyframes, useColorScheme } from "@mui/material/styles";
import { DASH, statusChips } from "@/lib/board-model";
import { CHROME, COLOR, cssGradient, MONO, tint } from "@/lib/tokens";
import {
  AlertIcon, BatteryIcon, ConfigIcon, CpuIcon, FanIcon, GpuIcon, HistoryIcon, JournalIcon, OverviewIcon, PluginIcon, PowerIcon,
  ThemeDarkIcon, ThemeLightIcon, ThemeSystemIcon,
} from "@/components/kit/icons";
import { usePoll } from "./usePoll";

// slug "" is the Overview at "/"; every other entry is served by app/[view]/page.tsx.
export const NAV = [
  { slug: "", label: "Overview", icon: OverviewIcon },
  { slug: "power", label: "Power budget", icon: PowerIcon },
  { slug: "fans", label: "Fans and curves", icon: FanIcon },
  { slug: "gpus", label: "GPUs", icon: GpuIcon },
  { slug: "cpu", label: "CPU", icon: CpuIcon },
  { slug: "ecoflow", label: "EcoFlow", icon: BatteryIcon },
  { slug: "plugins", label: "Plugins", icon: PluginIcon },
  { slug: "journal", label: "Journal", icon: JournalIcon },
  { slug: "history", label: "History", icon: HistoryIcon },
  { slug: "alerts", label: "Alerts", icon: AlertIcon },
  { slug: "config", label: "Config", icon: ConfigIcon },
];

const NAV_STORAGE_KEY = "boardctl.nav.collapsed";

const pulse = keyframes`
  from { box-shadow: 0 0 0 0 ${tint(COLOR.red, 0.5)}; }
  to { box-shadow: 0 0 0 6px transparent; }
`;

// The cycle visits system, light, dark, system. The glyph shows the chosen mode; the name carries it too.
const THEME_LABEL = { system: "System", light: "Light", dark: "Dark" } as const;
const THEME_NEXT = { system: "light", light: "dark", dark: "system" } as const;
const THEME_GLYPH = { system: ThemeSystemIcon, light: ThemeLightIcon, dark: ThemeDarkIcon } as const;

function ThemeToggle() {
  // mode is undefined until mount (and outside a provider), so server and first client render both show system.
  const { mode, setMode, colorScheme } = useColorScheme();
  const shown = mode ?? "system";
  const next = THEME_NEXT[shown];
  const resolved = shown === "system" && colorScheme ? ` (now ${THEME_LABEL[colorScheme as keyof typeof THEME_LABEL]})` : "";
  const label = `Theme: ${THEME_LABEL[shown]}${resolved}. Switch to ${THEME_LABEL[next]}`;
  const Glyph = THEME_GLYPH[shown];
  return (
    <Tooltip title={label}>
      <span>
        <IconButton size="small" aria-label={label} disabled={mode === undefined} onClick={() => setMode(next)} sx={{ width: 28, height: 28, mr: 1 }}>
          <Glyph fontSize="small" />
        </IconButton>
      </span>
    </Tooltip>
  );
}

export default function Frame({ user, active, children }: { user: string; active: string; children: ReactNode }) {
  const router = useRouter();
  const [collapsed, setCollapsed] = useState(false);
  useEffect(() => {
    try {
      setCollapsed(localStorage.getItem(NAV_STORAGE_KEY) === "1");
    } catch {
      // storage unavailable (private mode): keep the expanded default
    }
  }, []);
  const toggleNav = () => {
    const next = !collapsed;
    setCollapsed(next);
    try {
      localStorage.setItem(NAV_STORAGE_KEY, next ? "1" : "0");
    } catch {
      // storage unavailable: the toggle still works for this session
    }
  };
  const status = usePoll("/api/board/status");
  const chips = useMemo(() => statusChips(status.data), [status.data]);
  const now = new Date().toLocaleTimeString("en-US", { timeZone: "America/New_York", hour: "numeric", minute: "2-digit" });
  const signOut = async () => {
    await fetch("/api/auth/logout", { method: "POST" });
    router.replace("/signin");
  };
  const budgetColor = chips.budgetState === "enforcing" ? "primary" : chips.budgetState === "ok" || chips.budgetState === "on" ? "success" : "warning";
  return (
    <Box sx={{ display: "flex", minHeight: "100vh" }}>
      <AppBar position="fixed" color="inherit" elevation={0} sx={{ zIndex: (t) => t.zIndex.drawer + 1 }}>
        <Toolbar variant="dense">
          <IconButton
            size="small"
            aria-label={collapsed ? "Expand navigation" : "Collapse navigation"}
            aria-pressed={collapsed}
            onClick={toggleNav}
            sx={{ mr: 1 }}
          >
            ☰
          </IconButton>
          <Stack direction="row" spacing={1} sx={{ flex: 1, alignItems: "center" }}>
            <Box sx={{ width: 22, height: 22, borderRadius: "6px", backgroundImage: cssGradient("power", 135), color: CHROME.onAccent, display: "grid", placeItems: "center" }}>
              <PowerIcon sx={{ fontSize: 14 }} />
            </Box>
            <Typography variant="subtitle1">Board Center</Typography>
          </Stack>
          <Stack direction="row" spacing={1} sx={{ mr: 2, alignItems: "center" }}>
            <Chip size="small" variant="filled" color={chips.pluginsFaulted === 0 ? "success" : "warning"} label={`running ${chips.pluginsRunning}/${chips.pluginsTotal}`} />
            {chips.pluginsFaulted > 0 && <Chip size="small" variant="filled" color="error" label={`faulted ${chips.pluginsFaulted}`} />}
            <Chip size="small" variant="filled" color={budgetColor} label={`budget ${chips.budgetW ?? DASH} W ${chips.budgetState}`} />
            <Chip size="small" variant="filled" color={chips.policy ? "success" : "default"} label={`policy ${chips.policy ? "on" : "off"}`} />
            <Chip size="small" variant="filled" color={chips.drift === "configured" ? "info" : "default"} label={`drift ${chips.drift}`} />
            <Chip
              size="small" variant="filled" color={chips.tripped ? "error" : "default"} label={chips.tripped ?? "no trip"}
              sx={chips.tripped ? { animation: `${pulse} 1.2s ease-in-out infinite` } : undefined}
            />
            {status.stale && <Chip size="small" variant="filled" color="warning" label="stale" />}
            <Typography variant="caption" color="textSecondary" sx={{ fontFamily: MONO }}>
              {chips.commit === null ? DASH : chips.commit.slice(0, 7)} · {now} ET
            </Typography>
          </Stack>
          <ThemeToggle />
          <Typography variant="body2" sx={{ mr: 2 }}>{user}</Typography>
          <Button size="small" variant="outlined" color="inherit" onClick={signOut}>Sign out</Button>
        </Toolbar>
      </AppBar>
      <Drawer
        variant="permanent"
        sx={{
          width: collapsed ? 64 : { xs: 64, md: 220 }, flexShrink: 0,
          "& .MuiDrawer-paper": {
            top: 48, height: "calc(100% - 48px)", width: collapsed ? 64 : { xs: 64, md: 220 }, overflowX: "hidden",
          },
        }}
      >
        <List dense>
          {NAV.map((item) => {
            const button = (
              <ListItemButton
                key={item.label}
                aria-label={item.label}
                component={Link}
                href={item.slug === "" ? "/" : `/${item.slug}`}
                selected={item.slug === active}
              >
                <ListItemIcon sx={{ minWidth: 32, color: "inherit" }}>
                  <item.icon fontSize="small" />
                </ListItemIcon>
                {!collapsed && <ListItemText primary={item.label} sx={{ display: { xs: "none", md: "block" } }} />}
              </ListItemButton>
            );
            return collapsed ? (
              <Tooltip key={item.label} title={item.label} placement="right">{button}</Tooltip>
            ) : (
              button
            );
          })}
        </List>
      </Drawer>
      <Box component="main" sx={{ flex: 1, minWidth: 0, p: { xs: 1.5, md: 3 }, mt: "48px" }}>{children}</Box>
    </Box>
  );
}
