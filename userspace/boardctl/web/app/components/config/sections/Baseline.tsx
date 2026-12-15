"use client";

import { Panel } from "@/components/views/Panel";
import type { ConfigDraft } from "@/components/config/useConfigDraft";

/** The Versions and defaults tab: a placeholder until its packet lands (spec §8.6). */
export default function Baseline(_props: { draft: ConfigDraft }) {
  return (
    <Panel title="Versions and defaults">
      Built in a later packet.
    </Panel>
  );
}
