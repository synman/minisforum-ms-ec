"use client";

import { useState } from "react";
import { Alert, Box, Button, Paper, Tab, Tabs, Typography } from "@mui/material";
import { pathText } from "@/lib/config-schema";
import { ownerTab, TABS, type Tab as TabId } from "@/lib/config-sections";
import { COLOR } from "@/lib/tokens";
import { ConfigIcon } from "@/components/kit/icons";
import { SectionHeader } from "@/components/kit/SectionHeader";
import { Dim, LoadingBlock, StaleChip } from "@/components/kit/states";
import WriteNotice from "@/components/WriteNotice";
import ConfigChanges from "@/components/config/ConfigChanges";
import { useConfigDraft } from "@/components/config/useConfigDraft";
import Core from "@/components/config/sections/Core";
import Policy from "@/components/config/sections/Policy";
import Modules from "@/components/config/sections/Modules";
import Baseline from "@/components/config/sections/Baseline";

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

/** The Config page: one draft over the stored config, four tabs, a change bar, and the review dialog (spec §8.1). */
export default function Config() {
  const draft = useConfigDraft();
  const [tab, setTab] = useState<TabId>("board");
  const [reviewing, setReviewing] = useState(false);
  const changes = draft.edits.length;
  const faultsOffTab = draft.blocking.filter((f) => ownerTab(f.path) !== tab);

  const review = async () => {
    if (await draft.check()) setReviewing(true);
  };

  return (
    <Box>
      <SectionHeader variant="page" title="Config" icon={<ConfigIcon />} action={<StaleChip show={draft.stale} />} />
      {draft.schema !== null && Object.entries(draft.schema.skipped).map(([name, reason]) => (
        <Alert key={name} severity="warning" sx={{ mb: 2 }}>
          {`A schema file could not be read: ${name} (${reason}). Its section is not checked.`}
        </Alert>
      ))}
      {draft.baseFaults.length > 0 && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          {`The stored config has ${plural(draft.baseFaults.length, "fault")}. They do not block other changes.`}
          {draft.baseFaults.map((f) => <Box key={`${pathText(f.path)}|${f.code}`}>{f.message}</Box>)}
        </Alert>
      )}
      {draft.dropped.length > 0 && (
        <Alert severity="info" sx={{ mb: 2 }}>
          {`${plural(draft.dropped.length, "change")} no longer apply and were dropped: ${draft.dropped.map((e) => pathText(e.path)).join(", ")}.`}
        </Alert>
      )}
      {draft.loading && !draft.stale ? <LoadingBlock height={300} /> : draft.schema === null ? (
        <Alert severity="warning">The config schema could not be read, so editing is off.</Alert>
      ) : (
        <Dim when={draft.stale}>
          <Tabs value={tab} onChange={(_event, value: TabId) => setTab(value)} sx={{ mb: 2 }}>
            {TABS.map((t) => <Tab key={t.id} value={t.id} label={t.label} />)}
          </Tabs>
          {tab === "board" && <Core draft={draft} />}
          {tab === "policy" && <Policy draft={draft} />}
          {tab === "modules" && <Modules draft={draft} />}
          {tab === "baseline" && <Baseline draft={draft} />}
        </Dim>
      )}
      {changes > 0 && (
        <Paper elevation={6} sx={{ position: "sticky", bottom: 0, mt: 2, p: 2, display: "flex", alignItems: "center", gap: 2 }}>
          <Box sx={{ flexGrow: 1 }}>
            <Typography variant="body2">
              {plural(changes, "change")}
              {draft.blocking.length > 0 && (
                <Box component="span" sx={{ color: COLOR.red }}>{` · ${plural(draft.blocking.length, "fault")}`}</Box>
              )}
            </Typography>
            {faultsOffTab.map((f) => (
              <Typography key={`${pathText(f.path)}|${f.code}`} variant="body2" color="error">{f.message}</Typography>
            ))}
          </Box>
          <Button onClick={draft.discard}>Discard</Button>
          <Button variant="contained" onClick={() => { void review(); }} disabled={draft.phase === "checking" || draft.blocking.length > 0}>
            {draft.phase === "checking" ? "Checking…" : "Review changes"}
          </Button>
        </Paper>
      )}
      <ConfigChanges open={reviewing} draft={draft} onClose={() => setReviewing(false)} />
      <WriteNotice text={draft.notice?.text ?? null} ok={draft.notice?.ok ?? true} onClose={draft.clearNotice} />
    </Box>
  );
}
