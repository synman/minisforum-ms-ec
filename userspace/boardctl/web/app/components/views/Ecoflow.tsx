"use client";

import { useMemo } from "react";
import { Alert, Box, Typography } from "@mui/material";
import { actuatorRows } from "@/lib/board-model";
import { ecoflowModel, withUnit } from "@/lib/pages-model";
import { usePoll } from "@/components/usePoll";
import { useBoardWrite } from "@/components/useBoardWrite";
import SetDialog from "@/components/SetDialog";
import { ActuatorTable } from "./ActuatorTable";
import { Panel } from "./Panel";

export default function Ecoflow() {
  const status = usePoll("/api/board/status");
  const list = usePoll("/api/board/list");
  const rows = useMemo(() => actuatorRows(list.data, status.data), [list.data, status.data]);
  const { dialog, notice, open, onEvent } = useBoardWrite(rows);
  const m = useMemo(() => ecoflowModel(status.data, list.data), [status.data, list.data]);
  return (
    <Box>
      {notice && <Alert severity={notice === "Sent." ? "success" : "error"} sx={{ mb: 2 }}>{notice}</Alert>}
      <Panel title="Readings">
        <Typography variant="h5">{`input ${withUnit(m.inputW, " W")}`}</Typography>
        <Typography variant="h5">{`battery ${withUnit(m.batteryPct, "%")}`}</Typography>
      </Panel>
      <Panel title="Input, output, battery and charge limits">
        <ActuatorTable rows={m.actuators} onOpen={open} />
      </Panel>
      <SetDialog state={dialog} onEvent={onEvent} />
    </Box>
  );
}
