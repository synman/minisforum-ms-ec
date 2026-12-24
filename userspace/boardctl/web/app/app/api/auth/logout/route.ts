import { NextResponse } from "next/server";
import { logger } from "@/lib/log";
import { SESSION_COOKIE, sessionCookieOptions } from "@/lib/session";
import { logged } from "@/lib/route";

const log = logger("auth");

export const POST = logged("/api/auth/logout", async () => {
  const res = NextResponse.json({ ok: true });
  res.cookies.set(SESSION_COOKIE, "", { ...sessionCookieOptions, maxAge: 0 });
  log.debug("signed out"); // open to anyone, with no pace: a flood must not fill the log
  return res;
});
