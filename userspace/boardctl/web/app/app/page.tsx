import { redirect } from "next/navigation";
import { cookies } from "next/headers";
import Frame from "@/components/Frame";
import Overview from "@/components/Overview";
import { SESSION_COOKIE, verifySession } from "@/lib/session";

export const dynamic = "force-dynamic";

export default async function Page() {
  const jar = await cookies();
  const user = verifySession(jar.get(SESSION_COOKIE)?.value);
  if (!user) redirect("/signin");
  return (
    <Frame user={user}>
      <Overview />
    </Frame>
  );
}
