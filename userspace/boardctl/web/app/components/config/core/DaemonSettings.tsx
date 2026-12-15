"use client";

import { Box, Chip, Stack, Typography } from "@mui/material";
import { Panel } from "@/components/views/Panel";
import Field from "@/components/config/Field";
import type { ConfigDraft } from "@/components/config/useConfigDraft";
import { CORE_GROUPS } from "@/lib/config-sections";
import { asObject } from "@/lib/board-model";
import { startBound } from "@/lib/config-core";

/** The keys of one Board control group, in the order of CORE_GROUPS. */
const groupKeys = (group: string): string[] => CORE_GROUPS.find((g) => g.group === group)?.keys ?? [];

/** The start-bound chip and text under a restart key (spec §8.7, SB1 to SB5). */
function StartBound({ draft, name }: { draft: ConfigDraft; name: "socket" | "write_group" }) {
  const { chip, text } = startBound(name, draft.base, draft.doc, draft.status, asObject(draft.defaultsDoc));
  if (chip === null) return null;
  return (
    <Stack direction="row" spacing={1} sx={{ alignItems: "center", mt: -1, mb: 2 }}>
      <Chip size="small" label={chip} color={chip === "pending restart" ? "warning" : "default"} />
      <Typography variant="caption">{text}</Typography>
    </Stack>
  );
}

/** The Daemon panel and the Paths and access panel: the daemon's timings, then the paths and the two restart keys. */
export default function DaemonSettings({ draft }: { draft: ConfigDraft }) {
  return (
    <>
      <Panel title="Daemon">
        {groupKeys("daemon").map((key) => <Field key={key} host={draft} path={[key]} />)}
      </Panel>
      <Panel title="Paths and access">
        {groupKeys("paths").map((key) => (
          <Box key={key}>
            <Field host={draft} path={[key]} />
            {(key === "socket" || key === "write_group") && <StartBound draft={draft} name={key} />}
          </Box>
        ))}
      </Panel>
    </>
  );
}
