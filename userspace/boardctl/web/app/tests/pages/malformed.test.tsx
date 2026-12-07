// @vitest-environment jsdom
import type { ReactElement } from "react";
import { afterEach, describe, it, vi } from "vitest";
import { cleanup, render } from "@testing-library/react";
import Fans from "@/components/views/Fans";
import Power from "@/components/views/Power";
import Gpus from "@/components/views/Gpus";
import Cpu from "@/components/views/Cpu";
import Ecoflow from "@/components/views/Ecoflow";
import Plugins from "@/components/views/Plugins";
import Journal from "@/components/views/Journal";
import History from "@/components/views/History";
import Alerts from "@/components/views/Alerts";
import Config from "@/components/views/Config";
import { ROUTES, serve } from "./fixtures";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const MALFORMED: unknown[] = [
  null,
  [],
  "x",
  0,
  { ok: false },
  { plugins: { a: null }, budget: { split: [1, 2] } },
  { readings: "x", actuators: { k: null }, requests: [] },
  { doc: 3, expect: 4 },
  { doc: { clients: { policy: { profile: "q", profiles: { q: { "ec/pwm1": { points: "bad" } } } } } }, expect: "e" },
  { doc: { clients: { alerts: [1, 2] } }, readings: { "ec/temp_cpu": "hot" }, journal: "x" },
];

const VIEWS: [string, () => ReactElement][] = [
  ["Power", () => <Power />],
  ["Fans", () => <Fans />],
  ["GPUs", () => <Gpus />],
  ["CPU", () => <Cpu />],
  ["EcoFlow", () => <Ecoflow />],
  ["Plugins", () => <Plugins />],
  ["Journal", () => <Journal />],
  ["History", () => <History />],
  ["Alerts", () => <Alerts />],
  ["Config", () => <Config />],
];

describe("P5: every page renders for 10 malformed shapes without throwing", () => {
  for (const [name, view] of VIEWS) {
    it(`${name} survives every malformed shape`, async () => {
      for (const shape of MALFORMED) {
        const everywhere = Object.fromEntries(Object.keys(ROUTES).map((k) => [k, shape]));
        serve(everywhere, []);
        const { unmount } = render(view());
        await new Promise((r) => setTimeout(r, 15));
        unmount();
      }
    });
  }
});
