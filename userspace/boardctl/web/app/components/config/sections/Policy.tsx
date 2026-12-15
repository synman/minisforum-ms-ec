"use client";

import { useState } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";
import { Panel } from "@/components/views/Panel";
import Field from "@/components/config/Field";
import ProfileBar from "@/components/config/policy/ProfileBar";
import ProfileCurves from "@/components/config/policy/ProfileCurves";
import type { ConfigDraft } from "@/components/config/useConfigDraft";
import type { PolicyResult } from "@/lib/config-policy";
import { getAt, type Path } from "@/lib/config-schema";

const POLICY: Path = ["clients", "policy"];

const isObject = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);

/** The Policy profiles tab (spec §8.7): loop timings, the profile bar, and every profile's curves. */
export default function Policy({ draft }: { draft: ConfigDraft }) {
  const [editing, setEditing] = useState<string | null>(null);
  const value = getAt(draft.doc, POLICY);

  if (value === undefined) {
    const section = draft.schema?.sections.find((s) => s.section[0] === POLICY[0] && s.section[1] === POLICY[1]);
    return (
      <Panel title="Policy">
        <Box data-config-path={JSON.stringify(POLICY)}>
          <Typography variant="body2">The policy is not configured, so it drives nothing.</Typography>
          <Button variant="outlined" onClick={() => draft.set(POLICY, section?.default ?? {})}>
            Set up the policy
          </Button>
        </Box>
      </Panel>
    );
  }

  const policy = isObject(value) ? value : {};
  const profiles = isObject(policy.profiles) ? policy.profiles : {};
  const active = typeof policy.profile === "string" ? policy.profile : "";
  // The curves shown: the profile chosen in Editing while it still exists, else the active one.
  const shown = editing !== null && Object.prototype.hasOwnProperty.call(profiles, editing) ? editing : active;

  const commit = (result: PolicyResult) => {
    if ("error" in result) draft.notify(result.error, false);
    else draft.set(POLICY, result.value);
  };

  return (
    <Panel title="Policy">
      <Stack spacing={2}>
        <ProfileBar draft={draft} policy={policy} editing={shown} onEditing={setEditing} commit={commit} />
        <Field host={draft} path={[...POLICY, "period_s"]} />
        <Field host={draft} path={[...POLICY, "dwell_s"]} />
        <Box data-config-path={JSON.stringify([...POLICY, "profiles"])}>
          <ProfileCurves draft={draft} policy={policy} profile={shown} commit={commit} />
        </Box>
      </Stack>
    </Panel>
  );
}
