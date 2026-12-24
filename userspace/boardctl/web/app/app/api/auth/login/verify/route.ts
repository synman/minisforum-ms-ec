import { NextResponse } from "next/server";
import { takeAuthCall } from "@/lib/pace";
import type { AuthenticationResponseJSON } from "@simplewebauthn/server";
import {
  SESSION_COOKIE,
  SESSION_TTL_MS,
  SESSION_USER,
  sessionCookieOptions,
  signSession,
} from "@/lib/session";
import { isLocked, recordFailure, recordSuccess } from "@/lib/lockout";
import { logger } from "@/lib/log";
import { listCredentials, storeCounter, verifyAuthentication } from "@/lib/webauthn";
import { jsonBody, logged } from "@/lib/route";

const log = logger("auth");

export const POST = logged("/api/auth/login/verify", async (request: Request) => {
  if (!takeAuthCall()) {
    return NextResponse.json({ ok: false, error: "too many sign-in calls, wait a minute" }, { status: 429 });
  }
  if (isLocked()) {
    return NextResponse.json({ ok: false, error: "sign-in locked" }, { status: 429 });
  }
  const body = (await jsonBody(request)) as { response?: unknown } | null;
  if (typeof body?.response !== "object" || body.response === null) {
    return NextResponse.json({ ok: false, error: "missing assertion" }, { status: 400 });
  }
  const creds = await listCredentials();
  if (creds === null) {
    return NextResponse.json({ ok: false, error: "credential store unavailable" }, { status: 502 });
  }
  const verified = await verifyAuthentication(body.response as AuthenticationResponseJSON, creds);
  if (!verified) {
    recordFailure();
    return NextResponse.json({ ok: false, error: "sign-in failed" }, { status: 401 });
  }
  const stored = creds.find((c) => c.id === verified.id);
  if (stored && verified.newCounter > stored.counter && !(await storeCounter(verified.id, verified.newCounter))) {
    return NextResponse.json({ ok: false, error: "counter not stored" }, { status: 502 });
  }
  recordSuccess();
  log.info("signed in");
  const res = NextResponse.json({ ok: true });
  res.cookies.set(SESSION_COOKIE, signSession(SESSION_USER), {
    ...sessionCookieOptions,
    maxAge: SESSION_TTL_MS / 1000,
  });
  return res;
});
