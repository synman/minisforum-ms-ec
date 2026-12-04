"use client";

import { useMemo, useState } from "react";
import { Alert, Box, Button, Table, TableBody, TableCell, TableHead, TableRow } from "@mui/material";
import { DASH } from "@/lib/board-model";
import { pluginBody, pluginRows } from "@/lib/pages-model";
import { usePoll } from "@/components/usePoll";
import { sendBoardWrite } from "@/components/useBoardWrite";
import PreviewConfirm from "@/components/PreviewConfirm";
import { Panel } from "./Panel";

export default function Plugins() {
  const status = usePoll("/api/board/status");
  const list = usePoll("/api/board/list");
  const rows = useMemo(() => pluginRows(status.data, list.data), [status.data, list.data]);
  // The switch previews the exact object it will send. Confirm posts that same string and nothing else.
  const [pending, setPending] = useState<{ name: string; body: string } | null>(null);
  const [notice, setNotice] = useState<{ text: string; ok: boolean } | null>(null);

  const confirm = async () => {
    const p = pending;
    setPending(null);
    if (!p) return;
    const r = await sendBoardWrite(p.body);
    setNotice({ text: r.ok ? `${p.name}: sent.` : `${p.name}: not sent, ${r.error}`, ok: r.ok });
  };

  return (
    <Box>
      {notice && <Alert severity={notice.ok ? "success" : "error"} sx={{ mb: 2 }}>{notice.text}</Alert>}
      <Panel title="Plugins">
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>Name</TableCell>
              <TableCell>State</TableCell>
              <TableCell>Keys</TableCell>
              <TableCell>Error</TableCell>
              <TableCell>Switch</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map((r) => (
              <TableRow key={r.name}>
                <TableCell>{r.name}</TableCell>
                <TableCell>{r.state}</TableCell>
                <TableCell>{r.keys}</TableCell>
                <TableCell>{r.error || DASH}</TableCell>
                <TableCell>
                  <Button size="small" onClick={() => setPending({ name: r.name, body: pluginBody(r.name, r.enable) })}>
                    {r.enable ? "Turn on" : "Turn off"}
                  </Button>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </Panel>
      <PreviewConfirm
        open={pending !== null}
        title={`Plugin ${pending?.name ?? ""}`}
        body={pending?.body ?? ""}
        onConfirm={() => void confirm()}
        onCancel={() => setPending(null)}
      />
    </Box>
  );
}
