import { NextResponse } from "next/server";
import { bridgeCall } from "@/lib/bridge";
import { sessionUserFromRequest } from "@/lib/session";
import { jsonBody, logged } from "@/lib/route";

// POST only. The body is forwarded unchanged; the bridge checks keys, since and limit.
export const POST = logged("/api/history", async (request: Request) => {
  if (!sessionUserFromRequest(request)) {
    return NextResponse.json({ ok: false, error: "unauthorized" }, { status: 401 });
  }
  const body = await jsonBody(request);
  if (typeof body !== "object" || body === null || Array.isArray(body)) {
    return NextResponse.json({ ok: false, error: "body must be a JSON object" }, { status: 400 });
  }
  const reply = await bridgeCall("/history", { json: body });
  return NextResponse.json(reply.body, { status: reply.status });
});
