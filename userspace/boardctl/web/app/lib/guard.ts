// Server-side session check for every page. An unsigned or forged cookie signs the browser out to /signin.
import { redirect } from "next/navigation";
import { cookies } from "next/headers";
import { SESSION_COOKIE, verifySession } from "./session";

export async function requireUser(): Promise<string> {
  const jar = await cookies();
  const user = verifySession(jar.get(SESSION_COOKIE)?.value);
  if (!user) redirect("/signin");
  return user;
}
