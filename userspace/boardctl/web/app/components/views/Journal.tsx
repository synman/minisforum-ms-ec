"use client";

import { useMemo, useState } from "react";
import { Box, TextField, Typography } from "@mui/material";
import { journalLine, journalMatches, journalRows } from "@/lib/pages-model";
import { usePoll } from "@/components/usePoll";
import { Panel } from "./Panel";

export default function Journal() {
  const journal = usePoll("/api/board/journal");
  const [filter, setFilter] = useState("");
  const rows = useMemo(() => journalRows(journal.data), [journal.data]);
  const shown = rows?.filter((r) => journalMatches(r, filter)) ?? [];
  return (
    <Panel title="Journal">
      {rows === null ? (
        <Typography variant="body2" color="text.secondary">journal unavailable</Typography>
      ) : (
        <Box>
          <TextField size="small" label="Filter" value={filter} onChange={(e) => setFilter(e.target.value)} fullWidth sx={{ mb: 1 }} />
          {shown.length === 0 && <Typography variant="body2" color="text.secondary">no matching entries</Typography>}
          {shown.map((r, i) => (
            <Typography key={i} variant="body2" sx={{ fontFamily: "monospace", fontSize: 12 }}>{journalLine(r)}</Typography>
          ))}
        </Box>
      )}
    </Panel>
  );
}
