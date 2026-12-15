"use client";

import { Typography } from "@mui/material";
import { Panel } from "@/components/views/Panel";
import Field from "@/components/config/Field";
import AlertsForm from "@/components/config/modules/AlertsForm";
import DriftChecks from "@/components/config/modules/DriftChecks";
import DisplayForm from "@/components/config/modules/DisplayForm";
import PluginSettings from "@/components/config/modules/PluginSettings";
import type { ConfigDraft } from "@/components/config/useConfigDraft";

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);

/** The Modules tab (spec §8.7): alerts, drift checks, display, plugin settings, and any client section no schema describes. */
export default function Modules({ draft }: { draft: ConfigDraft }) {
  const doc = isObj(draft.doc) ? draft.doc : {};
  const clients = isObj(doc.clients) ? Object.keys(doc.clients) : [];
  const unschematic = clients.filter(
    (name) => !draft.schema?.sections.some((s) => s.section[0] === "clients" && s.section[1] === name),
  );
  return (
    <>
      <AlertsForm draft={draft} />
      <DriftChecks draft={draft} />
      <DisplayForm draft={draft} />
      <PluginSettings draft={draft} />
      {unschematic.length > 0 && (
        <Panel title="Other sections">
          {unschematic.map((name) => (
            <div key={name}>
              <Typography variant="body2">No schema is installed for this section.</Typography>
              <Field host={draft} path={["clients", name]} node={{ type: "json" }} label={name} />
            </div>
          ))}
        </Panel>
      )}
    </>
  );
}
