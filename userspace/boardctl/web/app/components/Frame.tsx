"use client";

import type { ReactNode } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { AppBar, Box, Button, Drawer, List, ListItemButton, ListItemText, Toolbar, Typography } from "@mui/material";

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
  const signOut = async () => {
    await fetch("/api/auth/logout", { method: "POST" });
    router.replace("/signin");
  };
  return (
    <Box sx={{ display: "flex", minHeight: "100vh" }}>
      <AppBar position="fixed" color="inherit" elevation={0} sx={{ zIndex: (t) => t.zIndex.drawer + 1 }}>
        <Toolbar variant="dense">
          <Typography variant="subtitle1" sx={{ flex: 1 }}>Board Center</Typography>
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
