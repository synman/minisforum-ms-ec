// @vitest-environment jsdom
// Component contracts with a stubbed fetch: P1 (preview and confirm), P4 (stale expect), P5 (malformed
// shapes never throw) and P6 (the plugin switch posts the previewed string).
import type { ReactElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import Fans from "@/components/views/Fans";
import Plugins from "@/components/views/Plugins";
import Power from "@/components/views/Power";
import Gpus from "@/components/views/Gpus";
import Cpu from "@/components/views/Cpu";
import Ecoflow from "@/components/views/Ecoflow";
import Journal from "@/components/views/Journal";
import History from "@/components/views/History";
import Alerts from "@/components/views/Alerts";
import Config from "@/components/views/Config";
import CurveEditor from "@/components/CurveEditor";
import SetDialog from "@/components/SetDialog";
import { gpuCard, GPU_CARDS, pluginBody } from "@/lib/pages-model";
import { CLOSED_DIALOG, reduce } from "@/lib/set-dialog";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const CONFIG = {
  doc: {
    budget_w: 400,
    clients: {
      alerts: { hot: { above: 90 } },
      policy: {
        profile: "quiet",
        profiles: { quiet: { "ec/pwm1": { input: "ec/temp_cpu", points: [[30, 40], [60, 120], [90, 200]], hysteresis: 3 } } },
      },
    },
  },
  expect: "sig-1",
};
const LIST = {
  readings: { "ec/pwm1": 120, "ec/temp_cpu": 61, "ec/fan_cpu": 1800 },
  actuators: { "ec/pwm1": { unit: "pwm", min: 0, max: 200, safe: 0, value: 120, floor: 0 } },
};
const STATUS = {
  plugins: { ec: { state: "off", error: null }, xe: { state: "running", error: null } },
  requests: { "ec/pwm1": { kind: "policy", value: 120 } },
  budget: { state: "ok", reason: "within budget", split: { "cpu-power/pl1_w": 100 } },
};

type Routes = Record<string, unknown>;

/** Serves the board routes; every /api/board/write call is recorded and answered with `writeReply`. */
function serve(routes: Routes, writes: string[], writeReply: unknown = { ok: true }) {
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url === "/api/board/write") {
      writes.push(String(init?.body));
      return new Response(JSON.stringify(writeReply), { status: 200 });
    }
    return new Response(JSON.stringify(routes[url] ?? {}), { status: 200 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

const ROUTES: Routes = { "/api/board/status": STATUS, "/api/board/list": LIST, "/api/board/config": CONFIG };

describe("P1: a curve is never sent without Preview and Confirm", () => {
  it("disables Save until a preview exists, then sends one config_put per Confirm", async () => {
    const writes: string[] = [];
    serve(ROUTES, writes);
    render(<Fans />);
    await screen.findByText(/CPU Fan curve/);
    const save = screen.getByRole("button", { name: "Save curve" });
    expect((save as HTMLButtonElement).disabled).toBe(true);

    const point = screen.getByRole("slider", { name: "point 1" });
    fireEvent.keyDown(point, { key: "ArrowUp" });
    fireEvent.click(screen.getByRole("button", { name: "Preview changes" }));
    fireEvent.click(await screen.findByRole("button", { name: "Save curve" }));
    const confirm = await screen.findByRole("button", { name: "Confirm" });
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    await waitFor(() => expect(writes.length).toBe(1));

    // A confirmed save clears its preview, so Save stays disabled and a second Confirm has nothing to send.
    await waitFor(() => expect((screen.getByRole("button", { name: "Save curve" }) as HTMLButtonElement).disabled).toBe(true));
    const body = JSON.parse(writes[0]);
    expect(body.op).toBe("config_put");
    expect(body.expect).toBe("sig-1");
    expect(body.doc.clients.policy.profiles.quiet["ec/pwm1"].points[1]).toEqual([60, 121]);
  });

  it("drops a preview when its curve is edited, so Save never sends points that were not previewed", async () => {
    const writes: string[] = [];
    serve(ROUTES, writes);
    render(<Fans />);
    await screen.findByText(/CPU Fan curve/);
    const point = screen.getByRole("slider", { name: "point 1" });
    fireEvent.keyDown(point, { key: "ArrowUp" });
    fireEvent.click(screen.getByRole("button", { name: "Preview changes" }));
    await waitFor(() => expect((screen.getByRole("button", { name: "Save curve" }) as HTMLButtonElement).disabled).toBe(false));
    fireEvent.keyDown(point, { key: "ArrowUp" });
    await waitFor(() => expect((screen.getByRole("button", { name: "Save curve" }) as HTMLButtonElement).disabled).toBe(true));
    expect(writes.length).toBe(0);
  });
});

describe("P3: a curve outside the actuator's range never previews", () => {
  it("refuses Preview when a list refresh narrowed the range below a point", async () => {
    const writes: string[] = [];
    const narrowed = { ...LIST, actuators: { "ec/pwm1": { ...LIST.actuators["ec/pwm1"], max: 100 } } };
    serve({ ...ROUTES, "/api/board/list": narrowed }, writes);
    render(<Fans />);
    await screen.findByText(/CPU Fan curve/);
    fireEvent.click(screen.getByRole("button", { name: "Preview changes" }));
    await screen.findByText(/y is outside the actuator's range/);
    expect((screen.getByRole("button", { name: "Save curve" }) as HTMLButtonElement).disabled).toBe(true);
    expect(writes.length).toBe(0);
  });
});

describe("config is read once, then only on Reload", () => {
  it("Config fetches on mount and again only when Reload is pressed", async () => {
    const fn = serve(ROUTES, []);
    render(<Config />);
    await screen.findByText(/"budget_w": 400/);
    await new Promise((r) => setTimeout(r, 2300));
    const reads = () => fn.mock.calls.filter((c) => String(c[0]) === "/api/board/config").length;
    expect(reads()).toBe(1);
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    await waitFor(() => expect(reads()).toBe(2));
  });
});

describe("P4: a stale expect reloads and never resends", () => {
  it("shows the changed-config notice and sends nothing more", async () => {
    const writes: string[] = [];
    const fn = serve(ROUTES, writes, { ok: false, error: "the config entry changed since it was read; nothing was written, read it again" });
    render(<Fans />);
    await screen.findByText(/CPU Fan curve/);
    fireEvent.keyDown(screen.getByRole("slider", { name: "point 0" }), { key: "ArrowUp" });
    fireEvent.click(screen.getByRole("button", { name: "Preview changes" }));
    fireEvent.click(await screen.findByRole("button", { name: "Save curve" }));
    const reads = () => fn.mock.calls.filter((c) => String(c[0]) === "/api/board/config").length;
    const before = reads();
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    await screen.findByText(/The config changed since it was read/);
    expect(reads()).toBeGreaterThan(before);
    await new Promise((r) => setTimeout(r, 2300));
    expect(writes.length).toBe(1);
  });
});

describe("P6: a plugin switch posts exactly the previewed object", () => {
  it("posts the same string the dialog showed", async () => {
    const writes: string[] = [];
    serve(ROUTES, writes);
    render(<Plugins />);
    fireEvent.click(await screen.findByRole("button", { name: "Turn on" }));
    const previewed = (await screen.findByText(pluginBody("ec", true))).textContent;
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(writes.length).toBe(1));
    expect(writes[0]).toBe(previewed);
    expect(writes[0]).toBe(pluginBody("ec", true));
  });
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

describe("Set opens the dialog from each view that lists actuators", () => {
  const act = { unit: "W", min: 1, max: 200, safe: 1, value: 100, floor: 90 };
  const cases: [string, () => ReactElement, string][] = [
    ["CPU", () => <Cpu />, "cpu-power/pl1_w"],
    ["EcoFlow", () => <Ecoflow />, "ecoflow/ac_charge_w"],
    ["GPUs", () => <Gpus />, "nvml-gpu/blackwell_power_limit_w"],
    ["GPUs offsets", () => <Gpus />, "nvml-gpu/blackwell_core_offset_mhz"],
  ];
  for (const [name, view, key] of cases) {
    it(`${name}: Set opens the dialog for ${key}`, async () => {
      serve({ ...ROUTES, "/api/board/list": { readings: {}, actuators: { [key]: act } } }, []);
      render(view());
      fireEvent.click((await screen.findAllByRole("button", { name: "Set" }))[0]);
      expect(await screen.findByText(`Set ${key}`)).toBeTruthy();
    });
  }
});

describe("Fans page: GPU fan rows", () => {
  it("renders the Blackwell and Ada duty rows beside the board fans", async () => {
    const list = { ...LIST, readings: { ...LIST.readings, "nvml-fan/blackwell_fan": 30, "nvml-fan/ada_fan": 35 } };
    serve({ ...ROUTES, "/api/board/list": list }, []);
    render(<Fans />);
    expect(await screen.findByText("Blackwell")).toBeTruthy();
    expect(screen.getByText("30%")).toBeTruthy();
    expect(screen.getByText("Ada")).toBeTruthy();
    expect(screen.getByText("35%")).toBeTruthy();
  });
});

describe("page table: one test per row", () => {
  it("page 1 Fans: titles the CPU curve with its input and hysteresis, and shows the drag hint", async () => {
    serve(ROUTES, []);
    render(<Fans />);
    expect(await screen.findByText("CPU Fan curve · input ec/temp_cpu · hysteresis 3 °C")).toBeTruthy();
    expect(screen.getByText("Drag points to edit. Values snap to whole degrees and PWM steps.")).toBeTruthy();
  });

  it("page 2 CurveEditor: marks the input's current value and labels both ends of the x axis", () => {
    render(<CurveEditor label="cpu" points={[[30, 40], [60, 120], [90, 200]]} bounds={{ min: 0, max: 200 }} onChange={() => {}} now={61.4} />);
    expect(screen.getByText("now 61 °C")).toBeTruthy();
    expect(screen.getByText("25 °C")).toBeTruthy();
    expect(screen.getByText("95 °C")).toBeTruthy();
    cleanup();
    render(<CurveEditor label="cpu" points={[[30, 40], [90, 200]]} bounds={{ min: 0, max: 200 }} onChange={() => {}} />);
    expect(screen.queryByText(/^now /)).toBeNull();
  });

  it("page 3 SetDialog: shows the now, stock and range line, the labelled fields and the exact JSON", () => {
    const opened = reduce(CLOSED_DIALOG, {
      type: "open",
      mode: "set",
      key: "nvml-gpu/blackwell_gfx_offset_mhz",
      info: { now: "+180", stock: "0", range: "-300 to +200", min: -300, max: 200 },
    }).state;
    const typed = reduce(opened, { type: "type", value: "150" }).state;
    const withReason = reduce(typed, { type: "reason", text: "quieter gaming profile" }).state;
    render(<SetDialog state={withReason} onEvent={() => {}} />);
    expect(screen.getByText("Now +180 · stock 0 · range -300 to 200")).toBeTruthy();
    expect(screen.getAllByText("New value")).toHaveLength(2);
    expect(screen.getAllByText("Reason, optional")).toHaveLength(2);
    expect(screen.getByRole("textbox", { name: "Value" })).toBeTruthy();
    expect(screen.getByRole("textbox", { name: "Reason" })).toBeTruthy();
    expect(screen.getByRole("checkbox", { name: "Persist across restarts" })).toBeTruthy();
    expect(screen.getByLabelText("Will send").textContent).toBe(
      '{"key":"nvml-gpu/blackwell_gfx_offset_mhz","op":"set","persist":true,"reason":"quieter gaming profile","value":150}',
    );
    expect(screen.getByRole("button", { name: "Confirm" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeTruthy();
  });

  it("page 4 GPUs: one card per GPU with whole-MHz clocks, the differ flag and VBIOS rows", async () => {
    serve(
      {
        ...ROUTES,
        "/api/board/list": {
          actuators: {},
          readings: {
            "nvml-gpu/blackwell_gfx_clock_mhz": 2100.4,
            "nvml-gpu/blackwell_mem_clock_mhz": 14001,
            "nvml-gpu/blackwell_offset_states_differ": 0,
            "nvml-gpu/blackwell_vbios_rev": 7,
            "nvml-gpu/ada_offset_states_differ": 3,
            "xe-b70-power/gt_act_mhz": 1800.6,
            "xe-b70-power/power_cap_w": 225,
          },
        },
      },
      [],
    );
    render(<Gpus />);
    expect(await screen.findByText(/gfx clock\s+2100 MHz/)).toBeTruthy();
    expect(screen.getByText(/mem clock\s+14001 MHz/)).toBeTruthy();
    expect(screen.getByText(/mem clock\s+—/)).toBeTruthy();
    expect(screen.getByText(/gt clock\s+1801 MHz/)).toBeTruthy();
    expect(screen.getByText(/power cap\s+225 W/)).toBeTruthy();
    expect(screen.getByText(/differ\s+P0=P2/)).toBeTruthy();
    expect(screen.getByText(/differ\s+P0≠P2/)).toBeTruthy();
    expect(screen.getByText(/nvml-gpu\/blackwell_vbios_rev\s+7/)).toBeTruthy();
  });

  it("page 5 Plugins: each row shows name, state, keys, error or —, and its switch", async () => {
    serve({ ...ROUTES, "/api/board/status": { ...STATUS, plugins: { ec: { state: "off", error: "boom" }, xe: { state: "running", error: null } } } }, []);
    render(<Plugins />);
    expect(await screen.findByText("boom")).toBeTruthy();
    expect(screen.getByText("ec/pwm1")).toBeTruthy();
    expect(screen.getByText("off")).toBeTruthy();
    expect(screen.getByRole("columnheader", { name: "Switch" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Turn on" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Turn off" })).toBeTruthy();
    expect(screen.getAllByText("—").length).toBeGreaterThan(0);
  });

  it("page 6 Journal: the filter hides a row that does not match", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [{ ts: 1, event: "set", key: "ec/pwm1", new: 120 }, { ts: 2, event: "set", key: "nvml/fan0", new: 40 }] } }, []);
    render(<Journal />);
    expect(await screen.findByText(/ec\/pwm1/)).toBeTruthy();
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "fan0" } });
    await waitFor(() => expect(screen.queryByText(/ec\/pwm1/)).toBeNull());
    expect(screen.getByText(/nvml\/fan0/)).toBeTruthy();
  });

  it("page 6 Journal: a reply with no entries array reads journal unavailable", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true } }, []);
    render(<Journal />);
    expect(await screen.findByText("journal unavailable")).toBeTruthy();
  });

  it("page 6 Journal: the newest entry renders above the older one", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [{ ts: 1, event: "set", key: "older/key" }, { ts: 2, event: "set", key: "newer/key" }] } }, []);
    render(<Journal />);
    const newer = await screen.findByText(/newer\/key/);
    const older = screen.getByText(/older\/key/);
    expect(newer.compareDocumentPosition(older) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("page 7 Alerts: the rules table lists each rule, and no fixture journal means none in the journal", async () => {
    serve(ROUTES, []);
    render(<Alerts />);
    expect(await screen.findByText("hot")).toBeTruthy();
    expect(screen.getByText('{"above":90}')).toBeTruthy();
    expect(screen.getByText("none in the journal")).toBeTruthy();
  });

  it("page 7 Alerts: lists the trip and faulted-plugin entries under Recent alert events, and leaves out a set", async () => {
    serve({ ...ROUTES, "/api/board/journal": { ok: true, entries: [
      { ts: 1, event: "trip", reason: "hot", source: "alerts" },
      { ts: 2, event: "set", key: "ec/pwm2", new: 120 },
      { ts: 3, event: "plugin", name: "ecoflow", new: "faulted" },
    ] } }, []);
    render(<Alerts />);
    expect(await screen.findByText("Recent alert events")).toBeTruthy();
    expect(await screen.findByText(/trip \(hot\) alerts$/)).toBeTruthy();
    expect(screen.getByText(/plugin ecoflow →faulted$/)).toBeTruthy();
    expect(screen.queryByText(/ec\/pwm2/)).toBeNull();
  });

  it("page 8 Config: read-only JSON with a Reload button", async () => {
    serve(ROUTES, []);
    render(<Config />);
    expect(await screen.findByText(/"budget_w": 400/)).toBeTruthy();
    expect(screen.getByText("Read-only. Edited only through the CLI.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Reload" })).toBeTruthy();
  });

  it("page 10 CPU: package temperature and power in whole units, trip at —, and no ec/temp_cpu caption", async () => {
    serve({ ...ROUTES, "/api/board/list": { actuators: {}, readings: { "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4": 61.6, "cpu/rapl.package-0.power_w": 38.4 } } }, []);
    render(<Cpu />);
    expect(await screen.findByText("62 °C")).toBeTruthy();
    expect(screen.getByText("trip at —")).toBeTruthy();
    expect(screen.getByText("38 W")).toBeTruthy();
    expect(screen.queryByText("ec/temp_cpu")).toBeNull();
  });

  it("page 11 EcoFlow: input and battery as whole numbers, — when missing", async () => {
    serve({ ...ROUTES, "/api/board/list": { actuators: {}, readings: { "ecoflow/input_watts": 123.6, "ecoflow/soc_percent": 55.2 } } }, []);
    render(<Ecoflow />);
    expect(await screen.findByText("input 124 W")).toBeTruthy();
    expect(screen.getByText("battery 55%")).toBeTruthy();
    cleanup();
    serve({ ...ROUTES, "/api/board/list": { actuators: {}, readings: {} } }, []);
    render(<Ecoflow />);
    expect(await screen.findByText("input —")).toBeTruthy();
    expect(screen.getByText("battery —")).toBeTruthy();
  });
});

describe("page 9 Power: each split bar is draw over limit, and the sum and budget_w lines", () => {
  it("names each split part, draws one bar at 25% for 50 W of 200 W, and reads the board sum against budget_w", async () => {
    serve(
      {
        ...ROUTES,
        "/api/board/status": {
          ...STATUS,
          budget: { state: "ok", reason: "within budget", split: { "nvml-gpu/blackwell_power_limit_w": 200, "nvml-gpu/ada_power_limit_w": 0, "cpu-power/pl2_w": 170 } },
        },
        "/api/board/list": { readings: { "nvml-gpu/blackwell_power_draw_w": 50, "nvml-gpu/ada_power_draw_w": 10, "cpu/rapl.package-0.power_w": 0 }, actuators: {} },
      },
      [],
    );
    render(<Power />);
    expect(await screen.findByText("Blackwell")).toBeTruthy();
    expect(await screen.findByText("Sum 60 W of 370 W")).toBeTruthy();
    expect(await screen.findByText("budget_w 400 W")).toBeTruthy();
    const bars = await screen.findAllByRole("progressbar");
    expect(bars).toHaveLength(2);
    expect(bars[0].getAttribute("aria-valuenow")).toBe("25");
  });

  it("page 9 Power: a split with no cpu-power/pl2_w renders the limit sum as — W, and a missing GPU draw renders the draw as —", async () => {
    const partialStatus = {
      ...STATUS,
      budget: { state: "ok", reason: "within budget", split: { "nvml-gpu/blackwell_power_limit_w": 200, "nvml-gpu/ada_power_limit_w": 0 } },
    };
    serve({ ...ROUTES, "/api/board/status": partialStatus, "/api/board/list": { readings: { "nvml-gpu/blackwell_power_draw_w": 50, "nvml-gpu/ada_power_draw_w": 10, "cpu/rapl.package-0.power_w": 0 }, actuators: {} } }, []);
    render(<Power />);
    expect(await screen.findByText("Sum 60 W of — W")).toBeTruthy();
    cleanup();
    serve({ ...ROUTES, "/api/board/status": partialStatus, "/api/board/list": { readings: { "nvml-gpu/blackwell_power_draw_w": 50, "cpu/rapl.package-0.power_w": 0 }, actuators: {} } }, []);
    render(<Power />);
    expect(await screen.findByText("Sum — W of — W")).toBeTruthy();
  });

  it("page 9 Power: with Blackwell and Ada draws but no CPU package reading, the draw renders — and the limit sum still shows", async () => {
    serve(
      {
        ...ROUTES,
        "/api/board/status": {
          ...STATUS,
          budget: { state: "ok", reason: "within budget", split: { "nvml-gpu/blackwell_power_limit_w": 200, "nvml-gpu/ada_power_limit_w": 0, "cpu-power/pl2_w": 170 } },
        },
        "/api/board/list": { readings: { "nvml-gpu/blackwell_power_draw_w": 50, "nvml-gpu/ada_power_draw_w": 10 }, actuators: {} },
      },
      [],
    );
    render(<Power />);
    expect(await screen.findByText("Sum — W of 370 W")).toBeTruthy();
  });

  it("page 9 Power: budget_w 399.6 renders as whole watts, budget_w 400 W", async () => {
    serve({ ...ROUTES, "/api/board/config": { doc: { budget_w: 399.6 }, expect: "sig" }, "/api/board/list": { readings: {}, actuators: {} } }, []);
    render(<Power />);
    expect(await screen.findByText("budget_w 400 W")).toBeTruthy();
  });
});

describe("B70 power draw: GPU card and the Power page row outside the budget", () => {
  const B70 = GPU_CARDS.find((c) => c.name === "B70")!;

  it("gpuCard B70 shows the power draw in W, — when the key is missing", () => {
    const shown = gpuCard({ actuators: {}, readings: { "xe-b70-power/power_draw_w": 140 } }, {}, B70);
    expect(shown.clocks).toContainEqual({ label: "power draw", value: "140 W" });
    const missing = gpuCard({ actuators: {}, readings: {} }, {}, B70);
    expect(missing.clocks).toContainEqual({ label: "power draw", value: "—" });
  });

  it("page 9 Power: the B70 row reads B70 · not in budget with its cap and draw, — when the draw is missing", async () => {
    serve({ ...ROUTES, "/api/board/list": { readings: { "xe-b70-power/power_cap_w": 275, "xe-b70-power/power_draw_w": 140 }, actuators: {} } }, []);
    render(<Power />);
    const row = (await screen.findByText("B70 · not in budget")).closest("tr");
    expect(row?.textContent).toBe("B70 · not in budget275 W140 W");
    cleanup();
    serve({ ...ROUTES, "/api/board/list": { readings: { "xe-b70-power/power_cap_w": 275 }, actuators: {} } }, []);
    render(<Power />);
    const bare = (await screen.findByText("B70 · not in budget")).closest("tr");
    expect(bare?.textContent).toBe("B70 · not in budget275 W—");
  });
});
