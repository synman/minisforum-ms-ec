import type { ComponentType } from "react";
import { notFound } from "next/navigation";
import Frame from "@/components/Frame";
import { requireUser } from "@/lib/guard";
import Power from "@/components/views/Power";
import Fans from "@/components/views/Fans";
import Gpus from "@/components/views/Gpus";
import Cpu from "@/components/views/Cpu";
import Ecoflow from "@/components/views/Ecoflow";
import Plugins from "@/components/views/Plugins";
import Journal from "@/components/views/Journal";
import History from "@/components/views/History";
import Alerts from "@/components/views/Alerts";
import Config from "@/components/views/Config";

export const dynamic = "force-dynamic";

const VIEWS: Record<string, ComponentType> = {
  power: Power,
  fans: Fans,
  gpus: Gpus,
  cpu: Cpu,
  ecoflow: Ecoflow,
  plugins: Plugins,
  journal: Journal,
  history: History,
  alerts: Alerts,
  config: Config,
};

export default async function Page({ params }: { params: Promise<{ view: string }> }) {
  const user = await requireUser();
  const { view } = await params;
  const View = Object.prototype.hasOwnProperty.call(VIEWS, view) ? VIEWS[view] : null;
  if (View === null) notFound();
  return (
    <Frame user={user} active={view}>
      <View />
    </Frame>
  );
}
