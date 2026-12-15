"use client";

import { useState } from "react";
import { Alert, Button, Chip, Table, TableBody, TableCell, TableHead, TableRow, Typography } from "@mui/material";
import { Panel } from "@/components/views/Panel";
import { usePoll } from "@/components/usePoll";
import CompareView, { type StoredVersion } from "@/components/config/baseline/CompareView";
import type { ConfigDraft } from "@/components/config/useConfigDraft";
import { versionWhen } from "@/lib/config-baseline";

const VERSIONS = "/api/board/config/versions";

type Header = { id: string; ts?: number; source?: string; outside?: boolean; bytes?: number; unreadable?: boolean };

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);

/** Past configs: the versions the daemon kept, each with Compare and Restore (spec §8.7 item 1). */
export default function VersionList({ draft }: { draft: ConfigDraft }) {
  const versions = usePoll(VERSIONS, null);
  const [compare, setCompare] = useState<StoredVersion | null>(null);
  const body = isObj(versions.data) ? versions.data : {};
  const headers = Array.isArray(body.versions) ? (body.versions as Header[]) : [];
  const error = typeof body.error === "string" ? body.error : null;

  /** One version whole, or null after the notice says why it could not be read. */
  const load = async (id: string): Promise<StoredVersion | null> => {
    const res = await fetch(`${VERSIONS}?id=${encodeURIComponent(id)}`, { cache: "no-store" });
    const reply: unknown = await res.json();
    if (!res.ok || !isObj(reply) || reply.ok === false || typeof reply.ts !== "number") {
      const text = isObj(reply) && typeof reply.error === "string" ? reply.error : "That version could not be read.";
      draft.notify(text, false);
      return null;
    }
    return { ts: reply.ts, doc: reply.doc };
  };

  const restore = async (id: string) => {
    const version = await load(id);
    if (version === null) return;
    draft.replace(version.doc);
    draft.notify("That version is loaded into your changes. Review and confirm to store it.", true);
  };

  const openCompare = async (id: string) => {
    const version = await load(id);
    if (version !== null) setCompare(version);
  };

  return (
    <Panel title="Past configs">
      {error !== null && <Alert severity="warning" sx={{ mb: 2 }}>{`Past configs are not being saved: ${error}`}</Alert>}
      <Button variant="outlined" onClick={versions.reload} sx={{ mb: 2 }}>Reload</Button>
      {headers.length === 0 ? (
        <Typography variant="body2">No past config is stored yet.</Typography>
      ) : (
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>Saved</TableCell>
              <TableCell>Changed by</TableCell>
              <TableCell>Size</TableCell>
              <TableCell />
            </TableRow>
          </TableHead>
          <TableBody>
            {headers.map((h) =>
              h.unreadable === true ? (
                <TableRow key={h.id}>
                  <TableCell colSpan={4}>{`${h.id} unreadable`}</TableCell>
                </TableRow>
              ) : (
                <TableRow key={h.id}>
                  <TableCell>{typeof h.ts === "number" ? versionWhen(h.ts) : ""}</TableCell>
                  <TableCell>
                    {h.source}
                    {h.outside === true && <Chip size="small" label="outside the daemon" sx={{ ml: 1 }} />}
                  </TableCell>
                  <TableCell>{`${h.bytes ?? 0} B`}</TableCell>
                  <TableCell>
                    <Button size="small" onClick={() => void openCompare(h.id)}>Compare</Button>
                    <Button size="small" onClick={() => void restore(h.id)}>Restore</Button>
                  </TableCell>
                </TableRow>
              ),
            )}
          </TableBody>
        </Table>
      )}
      <CompareView draft={draft} version={compare} onClose={() => setCompare(null)} />
    </Panel>
  );
}
