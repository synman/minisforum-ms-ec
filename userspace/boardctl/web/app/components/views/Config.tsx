"use client";

import type { ReactNode } from "react";
import { Accordion, AccordionDetails, AccordionSummary, Box, Button, Typography } from "@mui/material";
import { configOf } from "@/lib/pages-model";
import { COLOR, MONO } from "@/lib/tokens";
import { usePoll } from "@/components/usePoll";
import { ConfigIcon } from "@/components/kit/icons";
import { JsonBlock } from "@/components/kit/JsonBlock";
import { SectionHeader } from "@/components/kit/SectionHeader";
import { Dim, EmptyState, LoadingBlock, StaleChip } from "@/components/kit/states";
import { Panel } from "./Panel";

const isNested = (v: unknown): boolean => typeof v === "object" && v !== null;
const isPlainObject = (v: unknown): v is Record<string, unknown> => isNested(v) && !Array.isArray(v);

function summaryOf(v: unknown): ReactNode {
  if (Array.isArray(v)) return `${v.length} items`;
  if (isPlainObject(v)) return `${Object.keys(v).length} keys`;
  return <Box component="span" sx={{ color: COLOR.amber, fontFamily: MONO }}>{JSON.stringify(v)}</Box>;
}

/** One collapsible key. A value that is not an object starts expanded. */
function Section({ name, value, children }: { name: string; value: unknown; children: ReactNode }) {
  return (
    <Accordion defaultExpanded={!isNested(value)} disableGutters>
      <AccordionSummary expandIcon={<Box component="span" aria-hidden>▾</Box>}>
        <Typography component="span" sx={{ fontFamily: MONO, fontWeight: 600, mr: 2 }}>{name}</Typography>
        <Typography component="span" variant="caption" color="text.secondary">{summaryOf(value)}</Typography>
      </AccordionSummary>
      <AccordionDetails>{children}</AccordionDetails>
    </Accordion>
  );
}

export default function Config() {
  const config = usePoll("/api/board/config", null);
  const { doc } = configOf(config.data);
  const waiting = config.data === null && !config.stale;
  return (
    <Box>
      <SectionHeader variant="page" title="Config" icon={<ConfigIcon />} action={<StaleChip show={config.stale} />} />
      <Dim when={config.stale}>
        <Panel
          title="Config"
          action={<Button size="small" variant="outlined" onClick={config.reload}>Reload</Button>}
        >
          <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>Read-only. Edited only through the CLI.</Typography>
          {waiting ? <LoadingBlock height={300} /> : doc === null ? <EmptyState text="no config entry" /> : !isPlainObject(doc) ? (
            <JsonBlock label="config" value={doc} />
          ) : (
            Object.entries(doc).map(([key, v]) => (
              <Section key={key} name={key} value={v}>
                {key === "clients" && isPlainObject(v)
                  ? Object.entries(v).map(([client, cv]) => (
                    <Section key={client} name={client} value={cv}>
                      <JsonBlock label={client} value={cv} />
                    </Section>
                  ))
                  : <JsonBlock label={key} value={v} />}
              </Section>
            ))
          )}
        </Panel>
      </Dim>
    </Box>
  );
}
