import { NextResponse } from "next/server";
import { takeAuthCall } from "@/lib/pace";
import type { RegistrationResponseJSON } from "@simplewebauthn/server";
import { logger } from "@/lib/log";
import { enrollTokenValid, storeCredential, verifyRegistration } from "@/lib/webauthn";
import { jsonBody, logged } from "@/lib/route";

const log = logger("auth");

export const POST = logged("/api/auth/register/verify", async (request: Request) => {
  if (!takeAuthCall()) {
    return NextResponse.json({ ok: false, error: "too many sign-in calls, wait a minute" }, { status: 429 });
  }
  const body = (await jsonBody(request)) as
    | { t?: unknown; response?: unknown }
    | null;
  const token = typeof body?.t === "string" ? body.t : "";
  if (!token || !(await enrollTokenValid(token))) {
    return NextResponse.json({ ok: false, error: "invalid enrollment link" }, { status: 403 });
  }
  if (typeof body?.response !== "object" || body.response === null) {
    return NextResponse.json({ ok: false, error: "missing registration response" }, { status: 400 });
  }
  const credential = await verifyRegistration(body.response as RegistrationResponseJSON);
  if (!credential) {
    return NextResponse.json({ ok: false, error: "registration not verified" }, { status: 400 });
  }
  if (!(await storeCredential(token, credential))) {
    return NextResponse.json({ ok: false, error: "enrollment link is no longer valid" }, { status: 403 });
  }
  log.info("credential enrolled");
  return NextResponse.json({ ok: true });
});
