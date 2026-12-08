"use client";

import { useMemo } from "react";
import { Box, Table, TableBody, TableCell, TableContainer, TableHead, TableRow, Typography } from "@mui/material";
import { alertRows, configOf, journalLine, journalRows } from "@/lib/pages-model";
import { COLOR, MONO, TEXT } from "@/lib/tokens";
import { usePoll } from "@/components/usePoll";
import { AlertIcon } from "@/components/kit/icons";
import { SectionHeader } from "@/components/kit/SectionHeader";
import { Dim, EmptyState, LoadingBlock, StaleChip } from "@/components/kit/states";
import { Panel } from "./Panel";

const SENDER_CAPTION = "The events the alert sender sends, read from the daemon journal. The sender keeps no record of its own sends.";

/** A rule's JSON value: a string is green, a number amber, anything else plain text. */
function ruleColour(rule: string): string {
  if (rule.startsWith('"')) return COLOR.green;
  if (/^-?\d/.test(rule)) return COLOR.amber;
  return TEXT.primary;
}

export default function Alerts() {
  const config = usePoll("/api/board/config", null);
  const journal = usePoll("/api/board/journal");
  const rows = useMemo(() => alertRows(configOf(config.data).doc), [config.data]);
  const events = useMemo(
    () =>
      (journalRows(journal.data) ?? [])
        .filter((e) => e.event === "trip" || (e.event === "plugin" && e.new === "faulted"))
        .slice(0, 20),
    [journal.data],
  );
  const stale = config.stale || journal.stale;
  const configWaiting = config.data === null && !config.stale;
  const journalWaiting = journal.data === null && !journal.stale;

  return (
    <Box>
      <SectionHeader variant="page" title="Alerts" icon={<AlertIcon />} action={<StaleChip show={stale} />} />
      <Dim when={stale}>
        <Panel title="Alert rules (read-only)" icon={<AlertIcon />}>
          {configWaiting ? <LoadingBlock height={200} /> : rows.length === 0 ? (
            <Typography variant="body2" color="text.secondary">No alert rules in the config entry.</Typography>
          ) : (
            <TableContainer>
              <Table size="small">
                <TableHead>
                  <TableRow>
                    <TableCell>Rule</TableCell>
                    <TableCell>Value</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {rows.map((r) => (
                    <TableRow key={r.name}>
                      <TableCell sx={{ fontFamily: MONO, fontWeight: 600 }}>{r.name}</TableCell>
                      <TableCell>
                        <Box component="code" sx={{ color: ruleColour(r.rule), wordBreak: "break-all" }}>{r.rule}</Box>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
          )}
        </Panel>
        <Panel title="Recent alert events">
          <Typography variant="caption" color="text.secondary" component="div" sx={{ mb: 1 }}>{SENDER_CAPTION}</Typography>
          {journalWaiting ? <LoadingBlock height={160} /> : events.length === 0 ? (
            <EmptyState text="none in the journal" height={80} />
          ) : (
            events.map((e, i) => (
              <Box key={i} sx={{ display: "flex", alignItems: "center", gap: 1, py: 0.5 }}>
                <Box sx={{ width: 8, height: 8, borderRadius: "50%", flexShrink: 0, bgcolor: e.event === "trip" ? COLOR.red : COLOR.amber }} />
                <Typography variant="body2" sx={{ fontFamily: MONO, fontSize: 12 }}>{journalLine(e)}</Typography>
              </Box>
            ))
          )}
        </Panel>
      </Dim>
    </Box>
  );
}
