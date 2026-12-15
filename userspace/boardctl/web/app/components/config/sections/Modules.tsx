"use client";

import GenericSection from "@/components/config/GenericSection";
import type { ConfigDraft } from "@/components/config/useConfigDraft";
import type { Path } from "@/lib/config-schema";

const FIXED: Path[] = [["clients", "alerts"], ["clients", "drift"], ["clients", "ui"]];
const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);

/** The Modules tab: the three fixed client sections, each plugin entry in the document, and any other client section. */
export default function Modules({ draft }: { draft: ConfigDraft }) {
  const doc = isObj(draft.doc) ? draft.doc : {};
  const plugins = isObj(doc.plugins) ? Object.keys(doc.plugins) : [];
  const clients = isObj(doc.clients) ? Object.keys(doc.clients) : [];
  const paths: Path[] = [
    ...FIXED,
    ...plugins.map((name): Path => ["plugins", name]),
    ...clients.filter((name) => name !== "policy" && !FIXED.some((p) => p[1] === name)).map((name): Path => ["clients", name]),
  ];
  return (
    <>
      {paths.map((path) => {
        const title = draft.schema?.sections.find((s) => s.section[0] === path[0] && s.section[1] === path[1])?.title;
        return <GenericSection key={JSON.stringify(path)} host={draft} path={path} title={title ?? String(path[1])} />;
      })}
    </>
  );
}
