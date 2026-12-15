import { NextResponse } from "next/server";
import { daemonCall } from "@/lib/bridge";
import { sessionUserFromRequest } from "@/lib/session";

export async function GET(request: Request) {
  if (!sessionUserFromRequest(request)) {
    return NextResponse.json({ ok: false, error: "unauthorized" }, { status: 401 });
  }
  const reply = await daemonCall({ op: "config_defaults" });
  return NextResponse.json(reply.body, { status: reply.status });
}
