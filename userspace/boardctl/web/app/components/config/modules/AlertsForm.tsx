"use client";

import { Button, Typography } from "@mui/material";
import { Panel } from "@/components/views/Panel";
import Field from "@/components/config/Field";
import type { ConfigDraft } from "@/components/config/useConfigDraft";
import { getAt } from "@/lib/config-schema";

const ALERTS = ["clients", "alerts"] as const;
const KEYS = ["account_id", "group_id", "min_gap_s", "period_s", "session"];

/** The Alerts panel of the Modules tab (spec §8.7 item 1). */
export default function AlertsForm({ draft }: { draft: ConfigDraft }) {
  const value = getAt(draft.doc, [...ALERTS]);
  return (
    <Panel title="Alerts">
      {value === undefined ? (
        <>
          <Typography variant="body2">Alerts are not configured, so nothing is sent.</Typography>
          <Button variant="outlined" onClick={() => draft.set([...ALERTS], { account_id: "", group_id: "", session: "" })}>
            Set up alerts
          </Button>
        </>
      ) : (
        <>
          {KEYS.map((key) => (
            <Field key={key} host={draft} path={[...ALERTS, key]} />
          ))}
          <Button variant="text" onClick={() => draft.remove([...ALERTS])}>
            Remove alerts
          </Button>
        </>
      )}
      <Typography variant="caption" component="div">
        The Signal bearer stays in the vault and is never shown here.
      </Typography>
    </Panel>
  );
}
