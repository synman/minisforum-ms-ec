"use client";

import { useMemo, useState } from "react";
import { Box, TextField, Typography } from "@mui/material";
import { journalMatches, journalRows } from "@/lib/pages-model";
import { usePoll } from "@/components/usePoll";
import { Panel } from "./Panel";

export default function Journal() {
  const status = usePoll("/api/board/status");
  const [filter, setFilter] = useState("");
  const rows = useMemo(() => journalRows(status.data), [status.data]);
  const shown = rows?.filter((r) => journalMatches(r, filter)) ?? [];
  return (
    <Panel title="Journal">
      {rows === null ? (
        <Typography variant="body2" color="text.secondary">no journal in status</Typography>
      ) : (
        <Box>
          <TextField size="small" label="Filter" value={filter} onChange={(e) => setFilter(e.target.value)} fullWidth sx={{ mb: 1 }} />
          <Box component="pre" sx={{ fontSize: 12, m: 0, whiteSpace: "pre-wrap" }}>
            {shown.map((r) => JSON.stringify(r)).join("\n") || "no matching entries"}
          </Box>
        </Box>
      )}
    </Panel>
  );
}
