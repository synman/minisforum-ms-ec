// Which config tab owns which key (spec §8.6). Pure data and one routing function.
import type { Path } from "@/lib/config-schema";

export type Tab = "board" | "policy" | "modules" | "baseline";

export const TABS: { id: Tab; label: string }[] = [
  { id: "board", label: "Board control" },
  { id: "policy", label: "Policy profiles" },
  { id: "modules", label: "Modules" },
  { id: "baseline", label: "Versions and defaults" },
];

export const CORE_GROUPS: { group: string; title: string; keys: string[] }[] = [
  { group: "managed", title: "Managed keys and targets", keys: ["manage", "targets", "overrides"] },
  { group: "budget", title: "Power budget", keys: ["budget_w", "budget_min_w", "pl1_w", "pl2_min_w", "pl2_max_w", "split_w"] },
  { group: "trips", title: "Thermal trips", keys: ["trips", "trip_hysteresis", "trip_clear_ticks", "inputs"] },
  { group: "daemon", title: "Daemon", keys: ["tick_s", "tick_cap_s", "refresh_s", "vault_check_s", "journal_max_bytes"] },
  { group: "paths", title: "Paths and access", keys: ["journal", "plugins_dir", "socket", "write_group"] },
];

/** The tab that edits a path: policy profiles, then modules for other clients and plugins, then board control. */
export function ownerTab(path: Path): Tab {
  if (path[0] === "clients" && path[1] === "policy") return "policy";
  if (path[0] === "clients" || path[0] === "plugins") return "modules";
  if (CORE_GROUPS.some((g) => g.keys.includes(String(path[0])))) return "board";
  return "modules";
}
