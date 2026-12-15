"use client";

import type { ConfigDraft } from "@/components/config/useConfigDraft";
import ManagedKeys from "@/components/config/core/ManagedKeys";
import PowerBudget from "@/components/config/core/PowerBudget";
import Trips from "@/components/config/core/Trips";
import DaemonSettings from "@/components/config/core/DaemonSettings";

/** The Board control tab: five panels in the order of CORE_GROUPS (spec §8.6, §8.7). */
export default function Core({ draft }: { draft: ConfigDraft }) {
  return (
    <>
      <ManagedKeys draft={draft} />
      <PowerBudget draft={draft} />
      <Trips draft={draft} />
      <DaemonSettings draft={draft} />
    </>
  );
}
