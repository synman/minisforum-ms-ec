"use client";

import { useEffect, useState } from "react";
import type { ActuatorRow } from "@/lib/board-model";
import { CLOSED_DIALOG, reduce, type DialogEvent, type DialogMode, type DialogState } from "@/lib/set-dialog";

export type WriteResult = { ok: boolean; status: number; error: string | null };

/** POSTs one exact body to the write route. Nothing is retried here. */
export async function sendBoardWrite(body: string): Promise<WriteResult> {
  try {
    const res = await fetch("/api/board/write", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body,
      cache: "no-store",
    });
    const reply = (await res.json().catch(() => null)) as { ok?: unknown; error?: unknown } | null;
    const ok = res.ok && reply?.ok !== false;
    return { ok, status: res.status, error: ok ? null : String(reply?.error ?? res.status) };
  } catch {
    return { ok: false, status: 0, error: "the board is unreachable" };
  }
}

/** The Set and Clear dialog state, its notice, and the write it emits. Shared by every page with a Set. */
export function useBoardWrite(actuators: ActuatorRow[]) {
  const [dialog, setDialog] = useState<DialogState>(CLOSED_DIALOG);
  const [notice, setNotice] = useState<string | null>(null);

  // Keep an open dialog's "Now", stock and range current. Refresh never writes.
  useEffect(() => {
    const info = actuators.find((a) => a.key === dialog.key);
    if (dialog.open && info) {
      setDialog((prev) => reduce(prev, { type: "refresh", info: { now: info.now, stock: info.stock, range: info.range, min: info.min, max: info.max } }).state);
    }
  }, [actuators, dialog.open, dialog.key]);

  const postWrite = async (body: string): Promise<WriteResult> => {
    const result = await sendBoardWrite(body);
    setNotice(result.ok ? "Sent." : `Not sent: ${result.error}`);
    return result;
  };

  const open = (mode: DialogMode, row: ActuatorRow) => {
    setNotice(null);
    setDialog(
      reduce(CLOSED_DIALOG, {
        type: "open",
        mode,
        key: row.key,
        info: { now: row.now, stock: row.stock, range: row.range, min: row.min, max: row.max },
      }).state,
    );
  };

  const onEvent = (ev: DialogEvent) => {
    const r = reduce(dialog, ev);
    setDialog(r.state);
    if (r.effect) void postWrite(r.effect.body);
  };

  return { dialog, notice, setNotice, open, onEvent, postWrite };
}
