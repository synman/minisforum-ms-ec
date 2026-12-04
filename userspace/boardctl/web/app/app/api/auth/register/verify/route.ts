import { NextResponse } from "next/server";
import type { RegistrationResponseJSON } from "@simplewebauthn/server";
import { enrollTokenValid, storeCredential, verifyRegistration } from "@/lib/webauthn";

export async function POST(request: Request) {
  const body = (await request.json().catch(() => null)) as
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
  return NextResponse.json({ ok: true });
}
