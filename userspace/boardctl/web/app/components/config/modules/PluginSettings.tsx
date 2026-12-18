"use client";

import { useState } from "react";
import { Accordion, AccordionDetails, AccordionSummary, Stack, TextField, Typography } from "@mui/material";
import { Panel } from "@/components/views/Panel";
import Field from "@/components/config/Field";
import type { ConfigDraft } from "@/components/config/useConfigDraft";
import { StatePill } from "@/components/kit/chips";
import { getAt } from "@/lib/config-schema";

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);

/** The schema fields of a plugin's section, other than its switch. */
function fieldNames(draft: ConfigDraft, name: string): string[] {
  const section = draft.schema?.sections.find((s) => s.section[0] === "plugins" && s.section[1] === name);
  const fields = section !== undefined && isObj(section.schema.fields) ? Object.keys(section.schema.fields) : [];
  return fields.filter((f) => f !== "enabled");
}

/**
 * The keys of a plugin entry that no schema describes, in one JSON box. Editing it changes only those keys:
 * a key the switch or a schema field describes keeps the stored value, whatever the box says.
 */
function OtherFields({ draft, name, entry, known }: { draft: ConfigDraft; name: string; entry: Record<string, unknown>; known: string[] }) {
  const other = Object.fromEntries(Object.entries(entry).filter(([k]) => !known.includes(k)));
  // The text the person is typing; null while the box shows the document's own value.
  const [typed, setTyped] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  if (Object.keys(other).length === 0) return null;
  return (
    <TextField
      label="Other fields"
      multiline
      fullWidth
      value={typed ?? JSON.stringify(other, null, 2)}
      error={error !== null}
      helperText={error ?? undefined}
      onChange={(e) => {
        setTyped(e.target.value);
        let parsed: unknown;
        try {
          parsed = JSON.parse(e.target.value);
        } catch {
          setError("Not valid JSON.");
          return;
        }
        if (!isObj(parsed)) {
          setError("Not valid JSON.");
          return;
        }
        setError(null);
        setTyped(null);
        const described = Object.fromEntries(Object.entries(entry).filter(([k]) => known.includes(k)));
        const rest = Object.fromEntries(Object.entries(parsed).filter(([k]) => !known.includes(k)));
        draft.set(["plugins", name], { ...described, ...rest });
      }}
    />
  );
}

/** The Plugin settings panel of the Modules tab (spec §8.7 item 4): one accordion per plugin. */
export default function PluginSettings({ draft }: { draft: ConfigDraft }) {
  const status = isObj(draft.status) && isObj(draft.status.plugins) ? draft.status.plugins : {};
  const docPlugins = getAt(draft.doc, ["plugins"]);
  // A plugin with a schema section is listed even before the status or the document names it.
  const schemaPlugins = (draft.schema?.sections ?? []).filter((s) => s.section[0] === "plugins").map((s) => s.section[1]);
  const names = [...new Set([...Object.keys(status), ...(isObj(docPlugins) ? Object.keys(docPlugins) : []), ...schemaPlugins])].sort();
  return (
    <Panel title="Plugin settings">
      <Typography variant="body2" sx={{ mb: 2 }}>
        A switch here is saved with your other changes. The Plugins page switches at once.
      </Typography>
      <Stack spacing={1}>
        {names.map((name) => {
          const plugin = isObj(status[name]) ? (status[name] as Record<string, unknown>) : {};
          const state = typeof plugin.state === "string" ? plugin.state : "unknown";
          const entry = getAt(draft.doc, ["plugins", name]);
          const entryObj = isObj(entry) ? entry : {};
          const described = fieldNames(draft, name);
          return (
            <Accordion key={name} disableGutters>
              <AccordionSummary>
                <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
                  <Typography>{name}</Typography>
                  <StatePill state={state} />
                </Stack>
              </AccordionSummary>
              <AccordionDetails>
                <Field host={draft} path={["plugins", name, "enabled"]} />
                {described.map((field) => (
                  <Field key={field} host={draft} path={["plugins", name, field]} />
                ))}
                <OtherFields draft={draft} name={name} entry={entryObj} known={["enabled", ...described]} />
              </AccordionDetails>
            </Accordion>
          );
        })}
      </Stack>
    </Panel>
  );
}
