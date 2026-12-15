import { NextResponse } from "next/server";
import { daemonCall } from "@/lib/bridge";
import { sessionUserFromRequest } from "@/lib/session";

// POST, but a read op: the daemon checks the document and stores nothing. It never goes through /api/board/write.
export async function POST(request: Request) {
  if (!sessionUserFromRequest(request)) {
    return NextResponse.json({ ok: false, error: "unauthorized" }, { status: 401 });
  }
  let body: unknown;
  try {
    body = await request.json();
  } catch {
    body = undefined;
  }
  if (
    typeof body !== "object" ||
    body === null ||
    Array.isArray(body) ||
    !Object.prototype.hasOwnProperty.call(body, "doc")
  ) {
    return NextResponse.json({ ok: false, error: "body must be a JSON object with doc" }, { status: 400 });
  }
  const reply = await daemonCall({ op: "config_check", doc: (body as { doc: unknown }).doc });
  return NextResponse.json(reply.body, { status: reply.status });
}
