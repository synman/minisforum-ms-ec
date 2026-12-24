import { NextResponse } from "next/server";
import { daemonCall } from "@/lib/bridge";
import { sessionUserFromRequest } from "@/lib/session";
import { logged } from "@/lib/route";

export const GET = logged("/api/board/config/defaults", async (request: Request) => {
  if (!sessionUserFromRequest(request)) {
    return NextResponse.json({ ok: false, error: "unauthorized" }, { status: 401 });
  }
  const reply = await daemonCall({ op: "config_defaults" });
  return NextResponse.json(reply.body, { status: reply.status });
});
