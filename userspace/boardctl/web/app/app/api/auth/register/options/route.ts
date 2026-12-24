import { NextResponse } from "next/server";
import { takeAuthCall } from "@/lib/pace";
import { enrollTokenValid, listCredentials, registrationOptions } from "@/lib/webauthn";
import { jsonBody, logged } from "@/lib/route";

export const POST = logged("/api/auth/register/options", async (request: Request) => {
  if (!takeAuthCall()) {
    return NextResponse.json({ ok: false, error: "too many sign-in calls, wait a minute" }, { status: 429 });
  }
  const body = (await jsonBody(request)) as { t?: unknown } | null;
  const token = typeof body?.t === "string" ? body.t : "";
  if (!token || !(await enrollTokenValid(token))) {
    return NextResponse.json({ ok: false, error: "invalid enrollment link" }, { status: 403 });
  }
  const existing = await listCredentials();
  if (existing === null) {
    return NextResponse.json({ ok: false, error: "credential store unavailable" }, { status: 502 });
  }
  return NextResponse.json(await registrationOptions(existing));
});
