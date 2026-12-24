// Signed session cookie: HMAC-SHA256 over {user, exp}. The key lives in process memory,
// so a restart signs everyone out.
import { createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import { errorType, logger } from "./log";
import { processState } from "./process-state";

const log = logger("session");

export const SESSION_COOKIE = "boardctl_session";
export const SESSION_USER = "shell";
export const SESSION_TTL_MS = 7 * 24 * 60 * 60 * 1000;

const KEY = processState("session-key", () => randomBytes(32));

function mac(payload: string): Buffer {
  return createHmac("sha256", KEY).update(payload).digest();
}

export function signSession(user: string, now: number = Date.now()): string {
  const payload = Buffer.from(JSON.stringify({ user, exp: now + SESSION_TTL_MS })).toString("base64url");
  return `${payload}.${mac(payload).toString("base64url")}`;
}

/** Returns the user when the cookie is authentic and unexpired, else null. */
export function verifySession(value: string | undefined, now: number = Date.now()): string | null {
  if (!value) return null;
  const dot = value.indexOf(".");
  if (dot <= 0) return null;
  const payload = value.slice(0, dot);
  const given = Buffer.from(value.slice(dot + 1), "base64url");
  const expected = mac(payload);
  if (given.length !== expected.length || !timingSafeEqual(given, expected)) return null;
  let claims: unknown;
  try {
    claims = JSON.parse(Buffer.from(payload, "base64url").toString("utf8"));
  } catch (error) {
    log.info("session claims unreadable", { error: errorType(error) });
    return null;
  }
  if (typeof claims !== "object" || claims === null) return null;
  const { user, exp } = claims as { user?: unknown; exp?: unknown };
  if (user !== SESSION_USER || typeof exp !== "number" || !(exp > now)) return null;
  return user;
}

/** Reads the session cookie out of a request's Cookie header. */
export function sessionUserFromRequest(request: Request, now: number = Date.now()): string | null {
  const header = request.headers.get("cookie") ?? "";
  for (const part of header.split(";")) {
    const eq = part.indexOf("=");
    if (eq > 0 && part.slice(0, eq).trim() === SESSION_COOKIE) {
      return verifySession(part.slice(eq + 1).trim(), now);
    }
  }
  return null;
}

export const sessionCookieOptions = {
  httpOnly: true,
  secure: true,
  sameSite: "strict" as const,
  path: "/",
};
