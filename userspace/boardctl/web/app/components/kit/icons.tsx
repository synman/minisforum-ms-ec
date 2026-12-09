"use client";

import { SvgIcon, type SvgIconProps } from "@mui/material";

/** One outline icon per 24x24 path. Stroke is currentColor, so the icon takes its parent's colour. */
const outline = (d: string) =>
  function Icon(props: SvgIconProps) {
    return (
      <SvgIcon {...props} viewBox="0 0 24 24">
        <path d={d} fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />
      </SvgIcon>
    );
  };

export const OverviewIcon = outline("M4 4h7v9H4zM13 4h7v5h-7zM13 11h7v9h-7zM4 15h7v5H4z");
export const PowerIcon = outline("M13 2 5 14h6l-1 8 8-12h-6z");
export const FanIcon = outline("M12 12c0-4 2-7 5-7 1 3-1 6-5 7zM12 12c4 0 7 2 7 5-3 1-6-1-7-5zM12 12c0 4-2 7-5 7-1-3 1-6 5-7zM12 12c-4 0-7-2-7-5 3-1 6 1 7 5z");
export const GpuIcon = outline("M7 7h10v10H7zM10 3v4M14 3v4M10 17v4M14 17v4M3 10h4M3 14h4M17 10h4M17 14h4");
export const CpuIcon = outline("M6 6h12v12H6zM9.5 9.5h5v5h-5zM9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4");
export const BatteryIcon = outline("M4 8h14v8H4zM18 10.5h2v3h-2zM7 11v2M10 11v2");
export const PluginIcon = outline("M9 3v5M15 3v5M7 8h10v4a5 5 0 0 1-10 0zM12 17v4");
export const JournalIcon = outline("M5 6h14M5 12h14M5 18h9");
export const HistoryIcon = outline("M4 19V5M4 19h16M7 15l4-5 3 3 5-7");
export const AlertIcon = outline("M6 17h12l-1.5-2.5V10a4.5 4.5 0 0 0-9 0v4.5zM10.5 20h3");
export const ConfigIcon = outline("M5 7h8M17 7h2M5 17h2M11 17h8M15 5v4M9 15v4");
export const ThermoIcon = outline("M12 4a2 2 0 0 1 2 2v8.5a4 4 0 1 1-4 0V6a2 2 0 0 1 2-2z");

/** Theme cycle glyphs. System is a circle with its left half filled; it is not a single outline path, so it is drawn inline. */
export const ThemeSystemIcon = (props: SvgIconProps) => (
  <SvgIcon {...props} viewBox="0 0 24 24">
    <circle cx="12" cy="12" r="8" fill="none" stroke="currentColor" strokeWidth="1.8" />
    <path d="M12 4a8 8 0 0 0 0 16z" fill="currentColor" />
  </SvgIcon>
);
export const ThemeLightIcon = outline("M12 8.5a3.5 3.5 0 1 0 0 7 3.5 3.5 0 0 0 0-7zM12 2v2.5M12 19.5V22M2 12h2.5M19.5 12H22M4.9 4.9l1.8 1.8M17.3 17.3l1.8 1.8M4.9 19.1l1.8-1.8M17.3 6.7l1.8-1.8");
export const ThemeDarkIcon = outline("M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z");
