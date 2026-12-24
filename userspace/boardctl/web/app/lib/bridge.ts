// Server-side only. The bearer is read from disk on every call and never leaves the server.
import { readFile } from "node:fs/promises";
import { changed, errorType, logger } from "./log";

const log = logger("bridge");

export const BRIDGE_TIMEOUT_MS = 5000;

export const DAEMON_OPS = [
  "status", "list", "get", "set", "clear", "plugin", "config_put", "journal",
  "config_schema", "config_check", "config_defaults", "config_versions", "config_version",
] as const;
export type DaemonOp = (typeof DAEMON_OPS)[number];

export type BridgeReply = { status: number; body: unknown };

export function tokenFilePath(): string {
  return process.env.BRIDGE_TOKEN_FILE ?? "/run/boardctl-web/bridge-token";
}

export function bridgeUrl(): string {
  return process.env.BRIDGE_URL ?? "http://127.0.0.1:8791";
}

async function readBearer(): Promise<string> {
  return (await readFile(/*turbopackIgnore: true*/ tokenFilePath(), "utf8")).trim();
}

/** A lasting failure is said once, and once more when it ends; the browser's polls between them are DEBUG. */
function failed(message: string, path: string, error: string): void {
  (changed("bridge", `${message} ${error}`) ? log.warning : log.debug)(message, { path, error });
}

/** One HTTP call to the bridge. Failures become a 502 reply; nothing is thrown to the caller. */
export async function bridgeCall(
  path: string,
  init: { method?: "GET" | "POST"; json?: unknown } = {},
): Promise<BridgeReply> {
  let bearer: string;
  try {
    bearer = await readBearer();
  } catch (err) {
    failed("bridge token unreadable", path, errorType(err));
    return { status: 502, body: { ok: false, error: `bridge token unreadable: ${(err as Error).message}` } };
  }
  const headers: Record<string, string> = { Authorization: `Bearer ${bearer}` };
  let body: string | undefined;
  if (init.json !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(init.json);
  }
  const began = performance.now();
  try {
    const res = await fetch(`${bridgeUrl()}${path}`, {
      method: init.method ?? (body === undefined ? "GET" : "POST"),
      headers,
      body,
      signal: AbortSignal.timeout(BRIDGE_TIMEOUT_MS),
      cache: "no-store",
    });
    const text = await res.text();
    let parsed: unknown;
    try {
      parsed = text === "" ? null : JSON.parse(text);
    } catch (err) {
      failed("bridge returned non-JSON", path, errorType(err));
      return { status: res.status, body: { ok: false, error: "bridge returned non-JSON" } };
    }
    log.debug("bridge call", { path, status: res.status, ms: Math.round(performance.now() - began) });
    if (changed("bridge", "ok")) log.info("bridge answers");
    return { status: res.status, body: parsed };
  } catch (err) {
    failed("bridge unreachable", path, errorType(err));
    return { status: 502, body: { ok: false, error: `bridge unreachable: ${(err as Error).message}` } };
  }
}

/** Forward one daemon op through the bridge's POST /api. Only the ops in DAEMON_OPS are allowed through. */
export function daemonCall(request: Record<string, unknown>): Promise<BridgeReply> {
  const op = request.op;
  if (typeof op !== "string" || !(DAEMON_OPS as readonly string[]).includes(op)) {
    log.info("daemon op refused");
    return Promise.resolve({ status: 400, body: { ok: false, error: "unknown op" } });
  }
  return bridgeCall("/api", { json: request });
}
