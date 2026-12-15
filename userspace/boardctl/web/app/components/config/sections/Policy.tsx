"use client";

import GenericSection from "@/components/config/GenericSection";
import type { ConfigDraft } from "@/components/config/useConfigDraft";

/** The Policy profiles tab: the policy section, generic until its own packet (spec §8.6). */
export default function Policy({ draft }: { draft: ConfigDraft }) {
  return <GenericSection host={draft} path={["clients", "policy"]} title="Policy" />;
}
