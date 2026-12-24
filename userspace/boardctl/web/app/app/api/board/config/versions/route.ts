import { NextResponse } from "next/server";
import { daemonCall } from "@/lib/bridge";
import { sessionUserFromRequest } from "@/lib/session";
import { logged } from "@/lib/route";

// GET only. No id query lists the versions; ?id=<id> reads one. The id is passed as given; the daemon validates it.
export const GET = logged("/api/board/config/versions", async (request: Request) => {
  if (!sessionUserFromRequest(request)) {
    return NextResponse.json({ ok: false, error: "unauthorized" }, { status: 401 });
  }
  const id = new URL(request.url).searchParams.get("id");
  const reply = await daemonCall(id === null ? { op: "config_versions" } : { op: "config_version", id });
  return NextResponse.json(reply.body, { status: reply.status });
});
