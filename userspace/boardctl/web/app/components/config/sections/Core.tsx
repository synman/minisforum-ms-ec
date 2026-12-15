"use client";

import { Panel } from "@/components/views/Panel";
import Field from "@/components/config/Field";
import type { ConfigDraft } from "@/components/config/useConfigDraft";
import { CORE_GROUPS } from "@/lib/config-sections";

/** The Board control tab: every core key, one panel per group in the order of CORE_GROUPS (spec §8.6). */
export default function Core({ draft }: { draft: ConfigDraft }) {
  return (
    <>
      {CORE_GROUPS.map((g) => (
        <Panel key={g.group} title={g.title}>
          {g.keys.map((key) => <Field key={key} host={draft} path={[key]} />)}
        </Panel>
      ))}
    </>
  );
}
