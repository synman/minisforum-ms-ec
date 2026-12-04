"use client";

import { useMemo } from "react";
import { Alert, Box, Stack, Typography } from "@mui/material";
import { actuatorRows, DASH } from "@/lib/board-model";
import { cpuModel } from "@/lib/pages-model";
import { usePoll } from "@/components/usePoll";
import { useBoardWrite } from "@/components/useBoardWrite";
import SetDialog from "@/components/SetDialog";
import { ActuatorTable } from "./ActuatorTable";
import { Panel } from "./Panel";

export default function Cpu() {
  const status = usePoll("/api/board/status");
  const list = usePoll("/api/board/list");
  const rows = useMemo(() => actuatorRows(list.data, status.data), [list.data, status.data]);
  const { dialog, notice, open, onEvent } = useBoardWrite(rows);
  const m = useMemo(() => cpuModel(status.data, list.data), [status.data, list.data]);
  return (
    <Box>
      {notice && <Alert severity={notice === "Sent." ? "success" : "error"} sx={{ mb: 2 }}>{notice}</Alert>}
      <Stack direction={{ xs: "column", md: "row" }} spacing={2} sx={{ mb: 2 }}>
        <Panel title="Package temperature">
          <Typography variant="h5">{m.packageC === DASH ? DASH : `${m.packageC} °C`}</Typography>
          <Typography variant="caption" color="text.secondary">ec/temp_cpu, trip at 95 °C</Typography>
        </Panel>
        <Panel title="Package power">
          <Typography variant="h5">{m.packageW === DASH ? DASH : `${m.packageW} W`}</Typography>
          <Typography variant="caption" color="text.secondary">Sum of the RAPL package draws</Typography>
        </Panel>
      </Stack>
      <Panel title="PL1 and PL2">
        <ActuatorTable rows={m.limits} onOpen={open} />
      </Panel>
      <Panel title="Frequency">
        <Box component="pre" sx={{ fontSize: 12, m: 0 }}>
          {m.freq.map((r) => `${r.key}  ${r.value}`).join("\n") || "no frequency readings"}
        </Box>
      </Panel>
      <SetDialog state={dialog} onEvent={onEvent} />
    </Box>
  );
}
