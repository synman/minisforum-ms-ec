import { NextResponse } from "next/server";
import { daemonCall } from "@/lib/bridge";
import { logger } from "@/lib/log";
import { sessionUserFromRequest } from "@/lib/session";
import { jsonBody, logged } from "@/lib/route";

const log = logger("board");

const WRITE_OPS = ["set", "clear", "plugin", "config_put"];

export const POST = logged("/api/board/write", async (request: Request) => {
  if (!sessionUserFromRequest(request)) {
    return NextResponse.json({ ok: false, error: "unauthorized" }, { status: 401 });
  }
  const body = (await jsonBody(request)) as Record<string, unknown> | null;
  if (typeof body !== "object" || body === null || Array.isArray(body)) {
    return NextResponse.json({ ok: false, error: "body must be a JSON object" }, { status: 400 });
  }
  if (typeof body.op !== "string" || !WRITE_OPS.includes(body.op)) {
    return NextResponse.json({ ok: false, error: "op not allowed on write" }, { status: 400 });
  }
  const reply = await daemonCall(body);
  log.info("board write", { op: body.op, status: reply.status });
  return NextResponse.json(reply.body, { status: reply.status });
});
