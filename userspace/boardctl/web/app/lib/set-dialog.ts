// Set and Clear dialog state machine. Pure: the only effect is a write, emitted on Confirm.
// The emitted body is exactly the JSON shown in the preview, so W1 and W2 hold by construction.
import { canonicalJson, DASH } from "./board-model";

export const REASON_MAX = 200;

export type DialogMode = "set" | "clear";

export type DialogInfo = {
  now: string;
  stock: string;
  range: string;
  min: number | null;
  max: number | null;
  /** False when the config's manage list does not claim the key, so a Set takes control first. Absent: unknown. */
  managed?: boolean;
};

export type DialogState = {
  open: boolean;
  mode: DialogMode;
  key: string;
  value: string;
  persist: boolean;
  reason: string;
  info: DialogInfo;
};

export type DialogEvent =
  | { type: "open"; mode: DialogMode; key: string; info: DialogInfo }
  | { type: "type"; value: string }
  | { type: "reason"; text: string }
  | { type: "toggle" }
  | { type: "cancel" }
  | { type: "confirm" }
  | { type: "refresh"; info: DialogInfo };

export type DialogEffect = { type: "post"; body: string };

export type Payload = {
  op: DialogMode;
  key: string;
  persist: boolean;
  value?: number;
  reason?: string;
};

export const CLOSED_DIALOG: DialogState = {
  open: false,
  mode: "set",
  key: "",
  value: "",
  persist: true,
  reason: "",
  info: { now: DASH, stock: DASH, range: DASH, min: null, max: null },
};

const INTEGER = /^-?\d+$/;

/** The payload the dialog would send, or null when a set has no integer value. */
export function buildPayload(state: DialogState): Payload | null {
  const payload: Payload = { op: state.mode, key: state.key, persist: state.persist };
  if (state.mode === "set") {
    if (!INTEGER.test(state.value)) return null;
    const n = Number(state.value);
    if (!Number.isSafeInteger(n)) return null;
    payload.value = n;
  }
  if (state.reason !== "") payload.reason = state.reason;
  return payload;
}

/** The exact text shown after "Will send". */
export function previewText(state: DialogState): string | null {
  const payload = buildPayload(state);
  return payload === null ? null : canonicalJson(payload);
}

/** True when the typed integer is outside the actuator's range. A warning only; Confirm still sends. */
export function outOfRange(state: DialogState): boolean {
  if (state.mode !== "set" || !INTEGER.test(state.value)) return false;
  const n = Number(state.value);
  return (state.info.min !== null && n < state.info.min) || (state.info.max !== null && n > state.info.max);
}

export function reduce(
  state: DialogState,
  event: DialogEvent,
): { state: DialogState; effect?: DialogEffect } {
  switch (event.type) {
    case "open":
      return {
        state: { open: true, mode: event.mode, key: event.key, value: "", persist: true, reason: "", info: event.info },
      };
    case "type":
      return state.open && state.mode === "set" ? { state: { ...state, value: event.value } } : { state };
    case "reason":
      return state.open ? { state: { ...state, reason: event.text.slice(0, REASON_MAX) } } : { state };
    case "toggle":
      return state.open ? { state: { ...state, persist: !state.persist } } : { state };
    case "cancel":
      return { state: { ...state, open: false } };
    case "refresh":
      return { state: { ...state, info: event.info } };
    case "confirm": {
      if (!state.open) return { state };
      const body = previewText(state);
      if (body === null) return { state };
      return { state: { ...state, open: false }, effect: { type: "post", body } };
    }
  }
}
