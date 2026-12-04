import { NextResponse } from "next/server";
import { daemonCall } from "@/lib/bridge";
import { sessionUserFromRequest } from "@/lib/session";

const WRITE_OPS = ["set", "clear", "plugin", "config_put"];

export async function POST(request: Request) {
  if (!sessionUserFromRequest(request)) {
    return NextResponse.json({ ok: false, error: "unauthorized" }, { status: 401 });
  }
  const body = (await request.json().catch(() => null)) as Record<string, unknown> | null;
  if (typeof body !== "object" || body === null || Array.isArray(body)) {
    return NextResponse.json({ ok: false, error: "body must be a JSON object" }, { status: 400 });
  }
  if (typeof body.op !== "string" || !WRITE_OPS.includes(body.op)) {
    return NextResponse.json({ ok: false, error: "op not allowed on write" }, { status: 400 });
  }
  const reply = await daemonCall(body);
  return NextResponse.json(reply.body, { status: reply.status });
}
