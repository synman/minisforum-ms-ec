import { NextResponse } from "next/server";
import { bridgeCall } from "@/lib/bridge";
import { sessionUserFromRequest } from "@/lib/session";
import { logged } from "@/lib/route";

// GET only. The bridge answers {doc, expect} from one read of the config entry; the browser never sees the bridge.
export const GET = logged("/api/board/config", async (request: Request) => {
  if (!sessionUserFromRequest(request)) {
    return NextResponse.json({ ok: false, error: "unauthorized" }, { status: 401 });
  }
  const reply = await bridgeCall("/config");
  return NextResponse.json(reply.body, { status: reply.status });
});
