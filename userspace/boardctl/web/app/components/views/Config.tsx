"use client";

import { Box, Button, Typography } from "@mui/material";
import { configOf } from "@/lib/pages-model";
import { usePoll } from "@/components/usePoll";
import { Panel } from "./Panel";

export default function Config() {
  const config = usePoll("/api/board/config", null);
  const { doc } = configOf(config.data);
  return (
    <Panel title="Config">
      <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>Read-only. Edited only through the CLI.</Typography>
      <Button size="small" onClick={config.reload} sx={{ mb: 1 }}>Reload</Button>
      <Box component="pre" sx={{ fontSize: 12, m: 0, whiteSpace: "pre-wrap", wordBreak: "break-all" }}>
        {doc === null ? "no config entry" : JSON.stringify(doc, null, 2)}
      </Box>
    </Panel>
  );
}
