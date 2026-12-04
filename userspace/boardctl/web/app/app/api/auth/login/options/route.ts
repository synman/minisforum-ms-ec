import { NextResponse } from "next/server";
import { isLocked } from "@/lib/lockout";
import { authenticationOptions, listCredentials } from "@/lib/webauthn";

export async function POST() {
  if (isLocked()) {
    return NextResponse.json({ ok: false, error: "sign-in locked" }, { status: 429 });
  }
  const creds = await listCredentials();
  if (creds === null) {
    return NextResponse.json({ ok: false, error: "credential store unavailable" }, { status: 502 });
  }
  return NextResponse.json(await authenticationOptions(creds));
}
