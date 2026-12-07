"use client";

import { useEffect, useState } from "react";
import { Chip, Stack, Typography } from "@mui/material";
import { LineChart } from "@mui/x-charts/LineChart";
import { Panel } from "./Panel";

type Series = { label: string; key: string };
type Row = { t: number; r: Record<string, unknown> };

const TEMPERATURES: Series[] = [
  { label: "CPU pkg", key: "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4" },
  { label: "Blackwell", key: "nvml-fan/blackwell_temp" },
  { label: "Ada", key: "nvml-fan/ada_temp" },
  { label: "NVMe0", key: "hwmon-ro/nvme.nvme0.temp1" },
  { label: "EC sys2", key: "ec/temp_board2" },
];
const POWER: Series[] = [
  { label: "Blackwell", key: "nvml-gpu/blackwell_power_draw_w" },
  { label: "Ada", key: "nvml-gpu/ada_power_draw_w" },
  { label: "CPU package", key: "cpu/rapl.package-0.power_w" },
  { label: "B70", key: "xe-b70-power/power_draw_w" },
];
const FAN_RPM: Series[] = [
  { label: "CPU Fan", key: "ec/fan_cpu" },
  { label: "SYS Fan 1", key: "ec/fan_sys1" },
  { label: "SYS Fan 2", key: "ec/fan_sys2" },
  { label: "B70", key: "xe-b70/fan_rpm" },
];
const GPU_FAN_DUTY: Series[] = [
  { label: "Blackwell", key: "nvml-fan/blackwell_fan" },
  { label: "Ada", key: "nvml-fan/ada_fan" },
];
const KEYS = [...TEMPERATURES, ...POWER, ...FAN_RPM, ...GPU_FAN_DUTY].map((s) => s.key);
const WINDOWS = [
  { label: "1 h", seconds: 3600 },
  { label: "6 h", seconds: 21600 },
  { label: "12 h", seconds: 43200 },
];
const POLL_MS = 30_000;
const STALE_S = 300;
const NY = "America/New_York";
const HHMM = new Intl.DateTimeFormat("en-US", { timeZone: NY, hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
const HHMMSS_ZONE = new Intl.DateTimeFormat("en-US", {
  timeZone: NY,
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
  timeZoneName: "short",
});

// A row missing a key is a gap (null), never 0.
function seriesData(rows: Row[], specs: Series[]) {
  return specs.map((s) => ({
    label: s.label,
    data: rows.map((row) => {
      const v = row.r[s.key];
      return typeof v === "number" && Number.isFinite(v) ? v : null;
    }),
  }));
}

export default function History() {
  const [windowS, setWindowS] = useState(WINDOWS[0].seconds);
  const [reply, setReply] = useState<Row[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    const load = async () => {
      const since = Math.floor(Date.now() / 1000) - windowS;
      try {
        const res = await fetch("/api/history", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ keys: KEYS, since, limit: 5000 }),
          cache: "no-store",
        });
        if (res.status === 401) {
          window.location.assign("/signin");
          return;
        }
        const body = (await res.json()) as { ok?: boolean; rows?: Row[]; error?: string };
        if (!res.ok || body.ok === false || !Array.isArray(body.rows)) {
          throw new Error(body.error ?? `status ${res.status}`);
        }
        if (alive) {
          setReply(body.rows);
          setError(null);
        }
      } catch (err) {
        if (alive) setError(err instanceof Error ? err.message : String(err));
      }
    };
    void load();
    const id = setInterval(load, POLL_MS);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, [windowS]);

  const rows = reply ?? [];
  const newest = rows[rows.length - 1];
  const nowS = Date.now() / 1000;
  const xAxis = [{ scaleType: "point" as const, data: rows.map((row) => row.t), valueFormatter: (t: number) => HHMM.format(new Date(t * 1000)) }];

  return (
    <Panel title="History">
      <Stack direction="row" spacing={1} sx={{ mb: 2 }}>
        {WINDOWS.map((w) => (
          <Chip
            key={w.label}
            label={w.label}
            clickable
            variant={w.seconds === windowS ? "filled" : "outlined"}
            color={w.seconds === windowS ? "primary" : "default"}
            onClick={() => setWindowS(w.seconds)}
          />
        ))}
      </Stack>
      <Typography variant="body2" sx={{ mb: 0.5 }}>Temperatures °C</Typography>
      <LineChart height={260} xAxis={xAxis} series={seriesData(rows, TEMPERATURES)} />
      <Typography variant="body2" sx={{ mb: 0.5, mt: 2 }}>Power W</Typography>
      <LineChart height={260} xAxis={xAxis} series={seriesData(rows, POWER)} />
      <Typography variant="body2" sx={{ mb: 0.5, mt: 2 }}>Fan speed rpm</Typography>
      <LineChart height={260} xAxis={xAxis} series={seriesData(rows, FAN_RPM)} />
      <Typography variant="body2" sx={{ mb: 0.5, mt: 2 }}>GPU fan duty %</Typography>
      <LineChart height={260} xAxis={xAxis} series={seriesData(rows, GPU_FAN_DUTY)} />
      {reply !== null && (
        <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
          {newest === undefined ? "no rows in this window" : `${rows.length} rows · newest ${HHMMSS_ZONE.format(new Date(newest.t * 1000))}`}
        </Typography>
      )}
      {newest !== undefined && nowS - newest.t > STALE_S && (
        <Typography variant="body2" color="warning.main">the history recorder may not be running</Typography>
      )}
      {error !== null && (
        <Typography variant="body2" color="error">{`history unavailable: ${error}`}</Typography>
      )}
    </Panel>
  );
}
