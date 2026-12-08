"use client";

import { useMemo, useState } from "react";
import { Box, Chip, FormControlLabel, Switch, TextField, ToggleButton, ToggleButtonGroup, Typography } from "@mui/material";
import { SparkLineChart } from "@mui/x-charts/SparkLineChart";
import { DASH, text } from "@/lib/board-model";
import { journalLine, journalMatches, journalRows } from "@/lib/pages-model";
import { isNoopWrite, journalKind, perMinute, type JournalKind } from "@/lib/journal-model";
import { COLOR, DIVIDER, MONO, TEXT } from "@/lib/tokens";
import { usePoll } from "@/components/usePoll";
import { JournalIcon } from "@/components/kit/icons";
import { SectionHeader } from "@/components/kit/SectionHeader";
import { Dim, LoadingBlock, StaleChip } from "@/components/kit/states";
import { Panel } from "./Panel";

type KindFilter = "all" | "set" | "write" | "plugin" | "trip" | "other";
const KIND_FILTERS: KindFilter[] = ["all", "set", "write", "plugin", "trip", "other"];
const CHIP_COLOR = {
  set: "primary", clear: "warning", write: "default", plugin: "secondary", trip: "error", other: "info",
} as const satisfies Record<JournalKind, string>;
const MAX_ROWS = 500;

/** "set" also shows the clear entries. */
function inKindFilter(kind: JournalKind, filter: KindFilter): boolean {
  if (filter === "all") return true;
  if (filter === "set") return kind === "set" || kind === "clear";
  return kind === filter;
}

export default function Journal() {
  const journal = usePoll("/api/board/journal");
  const [filter, setFilter] = useState("");
  const [kindFilter, setKindFilter] = useState<KindFilter>("all");
  const [hideNoop, setHideNoop] = useState(true);
  const rows = useMemo(() => journalRows(journal.data), [journal.data]);
  const waiting = journal.data === null && !journal.stale;
  const all = rows ?? [];
  // Filter order: text, then kind, then the unchanged-write switch.
  const byKind = all.filter((r) => journalMatches(r, filter)).filter((r) => inKindFilter(journalKind(r), kindFilter));
  const visible = hideNoop ? byKind.filter((r) => !isNoopWrite(r)) : byKind;
  const hidden = byKind.length - visible.length;
  const activity = perMinute(visible, Date.now() / 1000, 30);
  const hasActivity = activity.some((c) => c > 0);

  return (
    <Box>
      <SectionHeader variant="page" title="Journal" icon={<JournalIcon />} action={<StaleChip show={journal.stale} />} />
      <Dim when={journal.stale}>
        <Panel title="Journal">
          {waiting ? <LoadingBlock height={300} /> : rows === null ? (
            <Typography variant="body2" color="text.secondary">journal unavailable</Typography>
          ) : (
            <Box>
              <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1.5, alignItems: "center", mb: 1 }}>
                <TextField size="small" label="Filter" value={filter} onChange={(e) => setFilter(e.target.value)} sx={{ minWidth: 220 }} />
                <ToggleButtonGroup
                  exclusive
                  size="small"
                  value={kindFilter}
                  onChange={(_, v: KindFilter | null) => {
                    if (v !== null) setKindFilter(v);
                  }}
                >
                  {KIND_FILTERS.map((k) => <ToggleButton key={k} value={k}>{k}</ToggleButton>)}
                </ToggleButtonGroup>
                <FormControlLabel
                  control={<Switch checked={hideNoop} onChange={(e) => setHideNoop(e.target.checked)} />}
                  label="Hide unchanged writes"
                />
              </Box>
              {hasActivity && (
                <Box sx={{ mb: 1 }}>
                  <SparkLineChart plotType="bar" height={40} color={COLOR.cyan} data={activity} />
                  <Typography variant="caption" color="text.secondary" component="div">changes per minute, last 30 minutes</Typography>
                </Box>
              )}
              <Typography variant="caption" color="text.secondary" component="div" sx={{ mb: 1 }}>
                {`${visible.length} of ${all.length} entries${hidden > 0 ? ` · ${hidden} unchanged writes hidden` : ""}`}
              </Typography>
              {visible.length === 0 && <Typography variant="body2" color="text.secondary">no matching entries</Typography>}
              {visible.slice(0, MAX_ROWS).map((e, i) => {
                const tokens = journalLine(e).split(" ");
                const differs = JSON.stringify(e.old) !== JSON.stringify(e.new);
                return (
                  <Box
                    key={i}
                    role="row"
                    sx={{ display: "flex", alignItems: "center", gap: 1.5, py: 0.5, borderBottom: `1px solid ${DIVIDER}` }}
                  >
                    <Typography component="span" sx={{ fontFamily: MONO, fontSize: 12, color: TEXT.secondary, width: 68, flexShrink: 0 }}>
                      {tokens[0]}
                    </Typography>
                    <Chip size="small" label={text(e.event) ?? DASH} color={CHIP_COLOR[journalKind(e)]} />
                    <Typography component="span" sx={{ fontFamily: MONO, fontSize: 12, color: differs ? TEXT.primary : TEXT.secondary }}>
                      {tokens.slice(2).join(" ")}
                    </Typography>
                  </Box>
                );
              })}
              {visible.length > MAX_ROWS && (
                <Typography variant="caption" color="text.secondary" component="div" sx={{ mt: 1 }}>showing the newest 500</Typography>
              )}
            </Box>
          )}
        </Panel>
      </Dim>
    </Box>
  );
}
