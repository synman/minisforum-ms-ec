"use client";

import { Button, Card, Stack, Typography } from "@mui/material";
import { Panel } from "@/components/views/Panel";
import Field from "@/components/config/Field";
import type { ConfigDraft } from "@/components/config/useConfigDraft";
import { getAt } from "@/lib/config-schema";

const DRIFT = ["clients", "drift"] as const;
const CHECK_KEYS = ["name", "path", "regex", "expect", "plugins"];
const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);

/** The Firmware drift checks panel of the Modules tab (spec §8.7 item 2). */
export default function DriftChecks({ draft }: { draft: ConfigDraft }) {
  const value = getAt(draft.doc, [...DRIFT]);
  const drift = isObj(value) ? value : null;
  const checks: unknown[] = drift !== null && Array.isArray(drift.checks) ? drift.checks : [];
  const checksPath = [...DRIFT, "checks"];
  return (
    <Panel title="Firmware drift checks">
      {drift === null ? (
        <>
          <Typography variant="body2">No drift checks are configured.</Typography>
          <Button
            variant="outlined"
            onClick={() => {
              const section = draft.schema?.sections.find((s) => s.section[0] === DRIFT[0] && s.section[1] === DRIFT[1]);
              draft.set([...DRIFT], section?.default ?? {});
            }}
          >
            Set up drift checks
          </Button>
        </>
      ) : (
        <>
          <Field host={draft} path={[...DRIFT, "period_s"]} />
          <Stack spacing={2} data-config-path={JSON.stringify(checksPath)}>
            {checks.map((check, i) => (
              <Card key={i} variant="outlined" sx={{ p: 2 }}>
                {CHECK_KEYS.map((key) => (
                  <Field key={key} host={draft} path={[...checksPath, i, key]} />
                ))}
                <Button variant="text" onClick={() => draft.set(checksPath, checks.filter((_, j) => j !== i))}>
                  Remove check
                </Button>
              </Card>
            ))}
          </Stack>
          <Button
            variant="outlined"
            onClick={() => draft.set(checksPath, [...checks, { name: "", path: "", regex: "", expect: "", plugins: [] }])}
          >
            Add a check
          </Button>
        </>
      )}
      <Typography variant="caption" component="div">
        A check can only turn plugins off. Turn them back on from the Plugins page.
      </Typography>
    </Panel>
  );
}
