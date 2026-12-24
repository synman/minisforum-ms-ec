import { NextResponse } from "next/server";
import { takeAuthCall } from "@/lib/pace";
import { isLocked } from "@/lib/lockout";
import { authenticationOptions, listCredentials } from "@/lib/webauthn";
import { logged } from "@/lib/route";

export const POST = logged("/api/auth/login/options", async () => {
  if (!takeAuthCall()) {
    return NextResponse.json({ ok: false, error: "too many sign-in calls, wait a minute" }, { status: 429 });
  }
  if (isLocked()) {
    return NextResponse.json({ ok: false, error: "sign-in locked" }, { status: 429 });
  }
  const creds = await listCredentials();
  if (creds === null) {
    return NextResponse.json({ ok: false, error: "credential store unavailable" }, { status: 502 });
  }
  return NextResponse.json(await authenticationOptions(creds));
});
