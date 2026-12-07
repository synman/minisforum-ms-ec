"use client";

import { useMemo } from "react";
import { Alert, Box, Typography } from "@mui/material";
import { actuatorRows, DASH } from "@/lib/board-model";
import { gpuCard, GPU_CARDS } from "@/lib/pages-model";
import { usePoll } from "@/components/usePoll";
import { useBoardWrite } from "@/components/useBoardWrite";
import SetDialog from "@/components/SetDialog";
import { ActuatorTable } from "./ActuatorTable";
import { Panel } from "./Panel";

export default function Gpus() {
  const status = usePoll("/api/board/status");
  const list = usePoll("/api/board/list");
  const rows = useMemo(() => actuatorRows(list.data, status.data), [list.data, status.data]);
  const { dialog, notice, open, onEvent } = useBoardWrite(rows);
  const cards = useMemo(() => GPU_CARDS.map((c) => gpuCard(list.data, status.data, c)), [list.data, status.data]);
  return (
    <Box>
      {notice && <Alert severity={notice === "Sent." ? "success" : "error"} sx={{ mb: 2 }}>{notice}</Alert>}
      {cards.map((card) => (
        <Panel key={card.name} title={card.name}>
          <Typography variant="caption" color="text.secondary">Clocks</Typography>
          <Box component="pre" sx={{ fontSize: 12, m: 0, mb: 1 }}>
            {card.clocks.map((c) => `${c.label}  ${c.value}`).join("\n")}
          </Box>
          <Typography variant="caption" color="text.secondary">Offsets by P-state</Typography>
          <ActuatorTable rows={card.offsets} onOpen={open} />
          {card.differ !== null && (
            <Box component="pre" sx={{ fontSize: 12, m: 0, mt: 1 }}>{`differ  ${card.differ}`}</Box>
          )}
          <Typography variant="caption" color="text.secondary">Other limits</Typography>
          <ActuatorTable rows={card.actuators.filter((a) => !card.offsets.includes(a))} onOpen={open} />
          <Typography variant="caption" color="text.secondary">VBIOS</Typography>
          <Box component="pre" sx={{ fontSize: 12, m: 0 }}>
            {card.vbios.map((r) => `${r.key}  ${r.value}`).join("\n") || DASH}
          </Box>
        </Panel>
      ))}
      <SetDialog state={dialog} onEvent={onEvent} />
    </Box>
  );
}
