import Frame from "@/components/Frame";
import Overview from "@/components/Overview";
import { requireUser } from "@/lib/guard";

export const dynamic = "force-dynamic";

export default async function Page() {
  const user = await requireUser();
  return (
    <Frame user={user} active="">
      <Overview />
    </Frame>
  );
}
