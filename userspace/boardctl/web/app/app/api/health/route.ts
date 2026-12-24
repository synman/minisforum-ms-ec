import { NextResponse } from "next/server";
import { logged } from "@/lib/route";

export const GET = logged("/api/health", async () => {
  return NextResponse.json({ ok: true });
});
