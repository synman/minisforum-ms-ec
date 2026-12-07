import { NextResponse } from "next/server";
import { bridgeCall } from "@/lib/bridge";
import { sessionUserFromRequest } from "@/lib/session";

// POST only. The body is forwarded unchanged; the bridge checks keys, since and limit.
export async function POST(request: Request) {
  if (!sessionUserFromRequest(request)) {
    return NextResponse.json({ ok: false, error: "unauthorized" }, { status: 401 });
  }
  const body = (await request.json().catch(() => null)) as unknown;
  if (typeof body !== "object" || body === null || Array.isArray(body)) {
    return NextResponse.json({ ok: false, error: "body must be a JSON object" }, { status: 400 });
  }
  const reply = await bridgeCall("/history", { json: body });
  return NextResponse.json(reply.body, { status: reply.status });
}
