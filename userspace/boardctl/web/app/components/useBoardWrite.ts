"use client";

import { useEffect, useState } from "react";
import type { ActuatorRow } from "@/lib/board-model";
import { CLOSED_DIALOG, reduce, type DialogEvent, type DialogMode, type DialogState } from "@/lib/set-dialog";
import { configOf, isManaged, isStaleRefusal, takeControlBody } from "@/lib/pages-model";
import { usePoll } from "@/components/usePoll";
import { curveButtonLabel } from "@/lib/curve-config";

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

/**
 * The Set and Clear dialog state, its notice, and the write it emits. Shared by every page with a Set.
 * `onConfigChange` runs whenever this hook reloads its config, so a page that polls the config itself reloads too.
 */
export function useBoardWrite(actuators: ActuatorRow[], onConfigChange?: () => void) {
  const [dialog, setDialog] = useState<DialogState>(CLOSED_DIALOG);
  const [notice, setNotice] = useState<string | null>(null);
  const [noticeOk, setNoticeOk] = useState(false);
  const [curveKey, setCurveKey] = useState<string | null>(null);
  const showNotice = (text: string, ok: boolean) => {
    setNotice(text);
    setNoticeOk(ok);
  };
  // Read once on mount, like Fans: the manage list a Set may need to claim its key into.
  const config = usePoll("/api/board/config", null);
  const { doc, expect } = configOf(config.data);
  // Unknown (undefined) until the config has loaded, so the dialog does not claim a key is unmanaged on a guess.
  const reload = () => {
    config.reload();
    onConfigChange?.();
  };
  const managedFlag = (key: string): boolean | undefined => (doc === null ? undefined : isManaged(doc, key));

  // Keep an open dialog's "Now", stock, range and managed flag current. Refresh never writes.
  useEffect(() => {
    const info = actuators.find((a) => a.key === dialog.key);
    if (dialog.open && info) {
      setDialog((prev) => reduce(prev, { type: "refresh", info: { now: info.now, stock: info.stock, range: info.range, min: info.min, max: info.max, managed: managedFlag(info.key) } }).state);
    }
  }, [actuators, dialog.open, dialog.key, doc]);

  const postWrite = async (body: string): Promise<WriteResult> => {
    const result = await sendBoardWrite(body);
    showNotice(result.ok ? "Sent." : `Not sent: ${result.error}`, result.ok);
    return result;
  };

  // A Set on a key the loaded manage list does not claim takes control first; the set goes only after that
  // succeeds. With the config unknown (not loaded or failed), the set goes alone and the daemon judges it.
  const sendSet = async (body: string, key: string) => {
    if (doc !== null && !isManaged(doc, key)) {
      const take = takeControlBody(doc, expect, key);
      if (take === null) {
        showNotice(`Not sent: the config cannot take control of ${key}.`, false);
        return;
      }
      const claimed = await sendBoardWrite(take);
      if (!claimed.ok) {
        if (isStaleRefusal(claimed.error)) {
          reload();
          showNotice("The config changed since it was read. It was reloaded and nothing was written.", false);
        } else {
          showNotice(`Not sent: ${claimed.error}`, false);
        }
        return;
      }
      reload();
    }
    await postWrite(body);
  };

  const open = (mode: DialogMode, row: ActuatorRow) => {
    setNotice(null);
    setDialog(
      reduce(CLOSED_DIALOG, {
        type: "open",
        mode,
        key: row.key,
        info: { now: row.now, stock: row.stock, range: row.range, min: row.min, max: row.max, managed: managedFlag(row.key) },
      }).state,
    );
  };

  const onEvent = (ev: DialogEvent) => {
    const r = reduce(dialog, ev);
    setDialog(r.state);
    if (!r.effect) return;
    if (dialog.mode === "set") void sendSet(r.effect.body, dialog.key);
    else void postWrite(r.effect.body);
  };

  return {
    dialog, notice, setNotice, noticeOk, showNotice, open, onEvent, postWrite,
    curveKey, openCurve: (key: string) => setCurveKey(key), closeCurve: () => setCurveKey(null),
    doc, expect, reloadConfig: config.reload,
    curveLabel: (key: string) => curveButtonLabel(doc, key),
  };
}
