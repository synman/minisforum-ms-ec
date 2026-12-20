// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import Frame from "@/components/Frame";
import Overview from "@/components/Overview";
import { SNAP_LIST, SNAP_STATUS } from "./fixtures/snap";
import { GRADIENT } from "@/lib/tokens";

const nav = vi.hoisted(() => ({ replace: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: nav.replace }) }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  nav.replace.mockReset();
});

const statusFixture = {
  plugins: { "nvml-gpu": { state: "running" }, ec: { state: "running" } },
  budget: {
    state: "on",
    split: {
      "nvml-gpu/blackwell_power_limit_w": 110,
      "nvml-gpu/ada_power_limit_w": 80,
      "cpu-power/pl1_w": 100,
      "cpu-power/pl2_w": 170,
    },
  },
  clients: { policy: {} },
  requests: { "ec/pwm1": { kind: "config" } },
};

// Draws sum to 80.22 W: both GPUs and one CPU package.
const gpuOnlyReadings = {
  "nvml-gpu/blackwell_power_draw_w": 41.82,
  "nvml-gpu/ada_power_draw_w": 38,
  "cpu/rapl.package-0.power_w": 0.4,
  "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4": 61.4,
  "nvml-fan/blackwell_temp": 52,
  "nvml-fan/ada_temp": 47,
  "hwmon-ro/xe.0000:89:00.0.temp1": 40,
  "ecoflow/input_watts": 312,
  "ecoflow/soc_percent": 84,
};

const fullReadings = {
  "nvml-gpu/blackwell_power_draw_w": 96,
  "nvml-gpu/ada_power_draw_w": 62,
  "cpu/rapl.package-0.power_w": 40,
  "cpu/rapl.package-1.power_w": 31,
};

const CONFIG = { doc: { budget_w: 400 }, expect: "sig" };

const overviewFetch = (status: unknown, list: unknown, config: unknown = CONFIG) =>
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      new Response(JSON.stringify(url.includes("/status") ? status : url.includes("/config") ? config : list), { status: 200 }),
    ),
  );

const card = (label: string) => within(screen.getByRole("group", { name: label }));
const valueOf = (label: string) => card(label).getByTestId("stat-value").textContent;
const captionOf = (label: string) => card(label).getByTestId("stat-caption").textContent;
const gaugeOf = (label: string) => card(label).queryByTestId("gauge");
const panel = (title: string) => screen.getByRole("heading", { name: title }).closest(".MuiCard-root") as HTMLElement;

describe("Overview", () => {
  it("renders each stat card with a Gauge at its rounded value and max", async () => {
    overviewFetch(statusFixture, { readings: gpuOnlyReadings, actuators: {} });
    render(<Overview />);
    await screen.findByText("input 312 W");
    expect(valueOf("Board draw")).toBe("80 W");
    expect(captionOf("Board draw")).toBe("of 400 W budget");
    expect(gaugeOf("Board draw")?.getAttribute("data-value")).toBe("80");
    expect(gaugeOf("Board draw")?.getAttribute("data-max")).toBe("400");
    expect(valueOf("CPU package")).toBe("61 °C");
    expect(captionOf("CPU package")).toBe("package sensor");
    expect(gaugeOf("CPU package")?.getAttribute("data-value")).toBe("61");
    expect(gaugeOf("CPU package")?.getAttribute("data-max")).toBe("100");
    expect(valueOf("Hottest GPU")).toBe("52 °C");
    expect(captionOf("Hottest GPU")).toBe("Blackwell");
    expect(gaugeOf("Hottest GPU")?.getAttribute("data-value")).toBe("52");
    expect(gaugeOf("Hottest GPU")?.getAttribute("data-max")).toBe("100");
    expect(valueOf("EcoFlow")).toBe("84%");
    expect(captionOf("EcoFlow")).toBe("input 312 W");
    expect(gaugeOf("EcoFlow")?.getAttribute("data-value")).toBe("84");
    expect(gaugeOf("EcoFlow")?.getAttribute("data-max")).toBe("100");
  });

  it("EcoFlow card: the spark plots the battery series, not input watts", async () => {
    const rows = [
      { t: 1, r: { "ecoflow/soc_percent": 80, "ecoflow/input_watts": 300 } },
      { t: 2, r: { "ecoflow/soc_percent": 81, "ecoflow/input_watts": 310 } },
      { t: 3, r: { "ecoflow/soc_percent": 82, "ecoflow/input_watts": 320 } },
    ];
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (url === "/api/history") return new Response(JSON.stringify({ ok: true, rows }), { status: 200 });
      if (url.includes("/status")) return new Response(JSON.stringify(statusFixture), { status: 200 });
      if (url.includes("/config")) return new Response(JSON.stringify(CONFIG), { status: 200 });
      return new Response(JSON.stringify({ readings: gpuOnlyReadings, actuators: {} }), { status: 200 });
    }));
    render(<Overview />);
    await vi.waitFor(() => {
      const spark = screen.getByRole("img", { name: "EcoFlow history" }).querySelector('[data-testid="spark"]');
      expect(spark?.getAttribute("data-values")).toBe("[80,81,82]");
    });
  });

  it("the CPU caption names the hottest core when a coretemp reading is present", async () => {
    overviewFetch(statusFixture, { readings: { ...gpuOnlyReadings, "hwmon-ro/coretemp.coretemp.0.temp2": 50 }, actuators: {} });
    render(<Overview />);
    await screen.findByText("input 312 W");
    expect(captionOf("CPU package")).toBe("hottest core 50 °C");
  });

  it("shows the split meters, whole watts and the exact sum line", async () => {
    overviewFetch(statusFixture, { readings: { ...gpuOnlyReadings, ...fullReadings }, actuators: {} });
    render(<Overview />);
    const split = panel("Power budget split");
    expect(await within(split).findByText("Sum 229 W of 360 W")).toBeTruthy();
    const meters = within(split);
    expect(Math.round(Number(meters.getByRole("progressbar", { name: "Blackwell" }).getAttribute("aria-valuenow")))).toBe(87);
    expect(meters.getByText("96 W of 110 W")).toBeTruthy();
    expect(meters.getByText("62 W of 80 W")).toBeTruthy();
    expect(meters.getByText("71 W of 100 W")).toBeTruthy();
    expect(meters.getByText("71 W of 170 W")).toBeTruthy();
    for (const name of ["Blackwell", "Ada", "CPU PL1", "CPU PL2"]) expect(meters.getByText(name)).toBeTruthy();
  });

  it("filters actuators: claimed hides a row with no source, all shows both", async () => {
    overviewFetch(statusFixture, {
      readings: gpuOnlyReadings,
      actuators: {
        "ec/pwm1": { value: 120, min: 0, max: 255, unit: "pwm", floor: 0 },
        "ec/pwm2": { value: 90, min: 0, max: 255, unit: "pwm", floor: 0 },
      },
    });
    render(<Overview />);
    await screen.findByText("Actuators · filter claimed");
    expect(await screen.findByText("ec/pwm1")).toBeTruthy();
    expect(screen.queryByText("ec/pwm2")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "all" }));
    expect(await screen.findByText("ec/pwm2")).toBeTruthy();
    expect(screen.getByText("Actuators · filter all")).toBeTruthy();
  });

  it("header chips show budget_w and drift, and the caption the commit's first 7 characters", async () => {
    overviewFetch(
      {
        ...statusFixture,
        budget: { ...statusFixture.budget, state: "enforcing" },
        budget_w: 400,
        commit: "9f3c2ab0d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6",
        clients: { policy: {}, drift: {} },
      },
      { readings: {}, actuators: {} },
    );
    const view = render(<Frame user="shell" active="overview"><Overview /></Frame>);
    expect(await screen.findByText("budget 400 W enforcing")).toBeTruthy();
    expect(screen.getByText("policy on")).toBeTruthy();
    expect(screen.getByText("drift configured")).toBeTruthy();
    expect(screen.getByText(/^9f3c2ab · /)).toBeTruthy();
    view.unmount();
    overviewFetch(
      { ...statusFixture, budget: { ...statusFixture.budget, state: "enforcing" }, clients: {} },
      { readings: {}, actuators: {} },
    );
    render(<Frame user="shell" active="overview"><Overview /></Frame>);
    expect(await screen.findByText("budget — W enforcing")).toBeTruthy();
    expect(screen.getByText("policy off")).toBeTruthy();
    expect(screen.getByText("drift absent")).toBeTruthy();
    expect(screen.getByText(/^— · /)).toBeTruthy();
  });

  it("renders no status chip row of its own; the chips live in the Frame", async () => {
    overviewFetch(statusFixture, { readings: gpuOnlyReadings, actuators: {} });
    render(<Overview />);
    await screen.findByText("input 312 W");
    expect(screen.queryByText("policy on")).toBeNull();
    expect(screen.queryByText(/ ET$/)).toBeNull();
  });

  it("Hottest GPU picks B70 when an xe temperature is highest, and names it", async () => {
    overviewFetch(statusFixture, { readings: { ...gpuOnlyReadings, "hwmon-ro/xe.0000:89:00.0.temp1": 75 }, actuators: {} });
    render(<Overview />);
    await screen.findByText("75 °C");
    expect(valueOf("Hottest GPU")).toBe("75 °C");
    expect(captionOf("Hottest GPU")).toBe("B70");
    expect(gaugeOf("Hottest GPU")?.getAttribute("data-value")).toBe("75");
  });

  it("board draw with no budget_w in the config shows of — budget and no gauge", async () => {
    overviewFetch(statusFixture, { readings: gpuOnlyReadings, actuators: {} }, { doc: {}, expect: "sig" });
    render(<Overview />);
    await screen.findByText("input 312 W");
    expect(valueOf("Board draw")).toBe("80 W");
    expect(captionOf("Board draw")).toBe("of — budget");
    expect(gaugeOf("Board draw")).toBeNull();
  });

  it("a card with no value shows — and no gauge, and nothing throws", async () => {
    overviewFetch({}, { readings: {}, actuators: {} });
    render(<Overview />);
    await screen.findByText("Board draw");
    await vi.waitFor(() => expect(valueOf("EcoFlow")).toBe("—"));
    expect(captionOf("EcoFlow")).toBe("input —");
    for (const label of ["Board draw", "CPU package", "Hottest GPU", "EcoFlow"]) {
      expect(valueOf(label)).toBe("—");
      expect(gaugeOf(label)).toBeNull();
    }
  });

  it("Overview on the live snapshot: stat cards, budget chip and the sum line", async () => {
    overviewFetch(SNAP_STATUS, SNAP_LIST, { doc: { budget_w: 400 }, expect: "e" });
    render(<Overview />);
    await screen.findByText("35 W");
    expect(valueOf("Board draw")).toBe("35 W");
    expect(captionOf("Board draw")).toBe("of 400 W budget");
    expect(gaugeOf("Board draw")?.getAttribute("data-value")).toBe("35");
    expect(gaugeOf("Board draw")?.getAttribute("data-max")).toBe("400");
    expect(valueOf("CPU package")).toBe("44 °C");
    expect(captionOf("CPU package")).toBe("hottest core 50 °C");
    expect(valueOf("Hottest GPU")).toBe("44 °C");
    expect(captionOf("Hottest GPU")).toBe("Ada");
    expect(valueOf("EcoFlow")).toBe("98%");
    expect(captionOf("EcoFlow")).toBe("input 59 W");
    expect(gaugeOf("EcoFlow")?.getAttribute("data-value")).toBe("98");
    expect(await screen.findByText("Sum 35 W of 360 W")).toBeTruthy();
    expect(screen.getByText("budget 400 W · 40 W unallocated")).toBeTruthy();
    const gpus = within(panel("GPUs"));
    expect(gpus.getByText("fan 30%")).toBeTruthy();
    expect(gpus.getByText("360 MHz")).toBeTruthy();
    expect(gpus.getByText("9 W of 110 W")).toBeTruthy();
  });

  it("the budget chip reads over by when the split limits exceed the budget", async () => {
    overviewFetch(SNAP_STATUS, SNAP_LIST, { doc: { budget_w: 300 }, expect: "e" });
    render(<Overview />);
    expect(await screen.findByText("over by 60 W")).toBeTruthy();
    expect(screen.getByText("over by 60 W").closest(".MuiChip-root")?.className).toContain("MuiChip-colorError");
  });

  it("the Source column is a StatePill for a requested actuator", async () => {
    const sourceCell = () => screen.queryAllByRole("gridcell").find((c) => c.getAttribute("data-field") === "source");
    overviewFetch(statusFixture, {
      readings: gpuOnlyReadings,
      actuators: { "ec/pwm1": { value: 120, min: 0, max: 255, unit: "pwm", floor: 0 } },
    });
    render(<Overview />);
    // "config" is also the CPU Fan's driver chip, so read the actuator grid's Source cell.
    await vi.waitFor(() => expect(sourceCell()?.textContent).toBe("config"));
    expect(sourceCell()?.querySelector(".MuiChip-root")).not.toBeNull();
  });

  it("the Overview page header shows its nav label and the stale chip", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string) =>
      new Response(JSON.stringify(url.includes("/list") ? { ok: false, error: "bridge down" } : {}), { status: url.includes("/list") ? 502 : 200 }),
    ));
    render(<Overview />);
    expect(screen.getByRole("heading", { name: "Overview", level: 2 })).toBeTruthy();
    expect(await screen.findByText("stale")).toBeTruthy();
  });

  it("Overview fans: seven dense rows, none reads n/a or —", async () => {
    overviewFetch(SNAP_STATUS, SNAP_LIST, { doc: { budget_w: 400 }, expect: "e" });
    render(<Overview />);
    await vi.waitFor(() => expect(screen.getAllByTestId("fan-speed").map((e) => e.textContent)).toEqual([
      "2,433 rpm", "8,837 rpm", "1,816 rpm", "100%", "1,035 rpm", "30%", "38%",
    ]));
    expect(screen.queryByText("n/a")).toBeNull();
  });

  it("Overview thermals: six sensors with band chips", async () => {
    overviewFetch(SNAP_STATUS, SNAP_LIST, { doc: { budget_w: 400 }, expect: "e" });
    render(<Overview />);
    const thermals = panel("Thermals");
    await vi.waitFor(() => expect(within(thermals).getAllByText("44 °C").length).toBeGreaterThan(0));
    const rowOf = (label: string) => within(within(thermals).getByText(label).parentElement as HTMLElement);
    expect(rowOf("CPU pkg").getByText("44 °C").closest("[data-band]")?.getAttribute("data-band")).toBe("cool");
    expect(rowOf("EC sys2").getByText("41 °C")).toBeTruthy();
    expect(rowOf("B70").getByText("28 °C")).toBeTruthy();
    for (const label of ["CPU pkg", "Blackwell", "Ada", "B70", "NVMe0", "EC sys2"]) expect(within(thermals).getByText(label)).toBeTruthy();
  });

  it("claimed lists every key in status.requests, a none-kind key included", async () => {
    overviewFetch(SNAP_STATUS, SNAP_LIST, { doc: { budget_w: 400 }, expect: "e" });
    render(<Overview />);
    await screen.findByText("Actuators · filter claimed");
    await vi.waitFor(() => expect(screen.getByText("ec/pwm1")).toBeTruthy());
    // ec/pwm2 is kind "none" in status.requests: the TUI's claimed list shows it.
    expect(screen.getByText("ec/pwm2")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "all" }));
    expect(await screen.findByText("ec/pwm2")).toBeTruthy();
  });

  it.each([
    { label: "a failed curve save", status: 500, body: { ok: false, error: "boom" }, text: "ec/pwm1: curve not saved, boom", colour: "colorError" },
    { label: "a good curve save", status: 200, body: { ok: true }, text: "ec/pwm1: curve saved.", colour: "colorSuccess" },
  ])("the notice shows $label with its own colour, from the dialog's ok flag", async ({ status, body, text, colour }) => {
    const config = {
      doc: { budget_w: 400, clients: { policy: { profile: "quiet", profiles: { quiet: { "ec/pwm1": { input: "ec/temp_board2", points: [[30, 0], [60, 121]] } } } } } },
      expect: "sig",
    };
    const list = { readings: gpuOnlyReadings, actuators: { "ec/pwm1": { value: 120, min: 0, max: 255, unit: "pwm", floor: 0 } } };
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST") return new Response(JSON.stringify(body), { status });
      return new Response(JSON.stringify(url.includes("/status") ? statusFixture : url.includes("/config") ? config : list), { status: 200 });
    }));
    render(<Overview />);
    await screen.findByText("ec/pwm1");
    const curveCell = await vi.waitFor(() => {
      const cell = screen.queryAllByRole("gridcell").find((c) => c.getAttribute("data-field") === "curve");
      if (!cell) throw new Error("no curve cell yet");
      return cell;
    });
    fireEvent.click(within(curveCell).getByRole("button", { name: "Edit curve" }));
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Input" }), { target: { value: "ec/fan_cpu" } });
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    const alert = (await screen.findByText(text)).closest(".MuiAlert-root");
    expect(alert?.className).toContain(`MuiAlert-${colour}`);
  });

  describe("config reload and write notices", () => {
    type Reply = { status: number; body: unknown };
    const LIST_PWM1 = { readings: gpuOnlyReadings, actuators: { "ec/pwm1": { value: 120, min: 0, max: 255, unit: "pwm", floor: 0 } } };
    const CURVE_CFG = {
      doc: { budget_w: 400, clients: { policy: { profile: "quiet", profiles: { quiet: { "ec/pwm1": { input: "ec/temp_board2", points: [[30, 0], [60, 121]] } } } } } },
      expect: "sig",
    };
    // ec/pwm1 is managed, so a Set goes straight to its write with no take-control write first.
    const SET_CFG = { doc: { budget_w: 400, manage: ["ec/pwm1"] }, expect: "sig" };

    // Serves status, list and config, and answers every POST with `write`. Counts config fetches.
    function stubBoard(opts: { config: unknown; write: Reply }) {
      const calls = { config: 0 };
      vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
        if (init?.method === "POST") return new Response(JSON.stringify(opts.write.body), { status: opts.write.status });
        if (url.includes("/config")) {
          calls.config += 1;
          return new Response(JSON.stringify(opts.config), { status: 200 });
        }
        return new Response(JSON.stringify(url.includes("/status") ? statusFixture : LIST_PWM1), { status: 200 });
      }));
      return calls;
    }

    const cellOf = (field: string) =>
      vi.waitFor(() => {
        const cell = screen.queryAllByRole("gridcell").find((c) => c.getAttribute("data-field") === field);
        if (!cell) throw new Error(`no ${field} cell yet`);
        return cell;
      });

    it("a saved curve reloads the config: the config is fetched again after the save", async () => {
      const calls = stubBoard({ config: CURVE_CFG, write: { status: 200, body: { ok: true } } });
      render(<Overview />);
      await screen.findByText("ec/pwm1");
      fireEvent.click(within(await cellOf("curve")).getByRole("button", { name: /^(View|Edit) curve$/ }));
      fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
      fireEvent.change(screen.getByRole("textbox", { name: "Input" }), { target: { value: "ec/fan_cpu" } });
      fireEvent.click(screen.getByRole("button", { name: "Preview" }));
      const before = calls.config;
      fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
      expect(await screen.findByText("ec/pwm1: curve saved.")).toBeTruthy();
      await vi.waitFor(() => expect(calls.config).toBeGreaterThan(before));
    });

    it.each([
      { label: "a refused Set", status: 500, body: { ok: false, error: "boom" }, text: "Not sent: boom", colour: "colorError" },
      { label: "a good Set", status: 200, body: { ok: true }, text: "Sent.", colour: "colorSuccess" },
    ])("the notice for $label has its own colour", async ({ status, body, text, colour }) => {
      stubBoard({ config: SET_CFG, write: { status, body } });
      render(<Overview />);
      await screen.findByText("ec/pwm1");
      fireEvent.click(within(await cellOf("set")).getByRole("button", { name: "Set" }));
      fireEvent.change(await screen.findByRole("textbox", { name: "Value" }), { target: { value: "100" } });
      fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
      const alert = (await screen.findByText(text)).closest(".MuiAlert-root");
      expect(alert?.className).toContain(`MuiAlert-${colour}`);
    });
  });

  it("the Curve column opens the curve dialog for that key", async () => {
    overviewFetch(statusFixture, {
      readings: gpuOnlyReadings,
      actuators: { "ec/pwm1": { value: 120, min: 0, max: 255, unit: "pwm", floor: 0 } },
    });
    render(<Overview />);
    await screen.findByText("ec/pwm1");
    const curveCell = await vi.waitFor(() => {
      const cell = screen.queryAllByRole("gridcell").find((c) => c.getAttribute("data-field") === "curve");
      if (!cell) throw new Error("no curve cell yet");
      return cell;
    });
    fireEvent.click(within(curveCell).getByRole("button", { name: /^(View|Edit) curve$/ }));
    // The config has no policy profile, so the dialog says so and offers no Edit or Add.
    expect(await screen.findByText("Curve: ec/pwm1")).toBeTruthy();
    expect(screen.getByText("The config has no active policy profile.")).toBeTruthy();
  });

  it("claimed shows exactly the keys in status.requests, including a none-kind key", async () => {
    const status = {
      ...statusFixture,
      requests: { "ec/pwm1": { kind: "config" }, "ec/pwm2": { kind: "none" } },
    };
    overviewFetch(status, {
      readings: gpuOnlyReadings,
      actuators: {
        "ec/pwm1": { value: 120, min: 0, max: 255, unit: "pwm", floor: 0 },
        "ec/pwm2": { value: 90, min: 0, max: 255, unit: "pwm", floor: 0 },
        "ec/pwm3": { value: 10, min: 0, max: 255, unit: "pwm", floor: 0 },
      },
    });
    render(<Overview />);
    await screen.findByText("Actuators · filter claimed");
    await vi.waitFor(() => expect(screen.getByText("ec/pwm1")).toBeTruthy());
    expect(screen.getByText("ec/pwm2")).toBeTruthy();
    expect(screen.queryByText("ec/pwm3")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "all" }));
    expect(await screen.findByText("ec/pwm3")).toBeTruthy();
  });
});

describe("Overview CPU load card", () => {
  it("shows the CPU load card with the percent and the caption", async () => {
    overviewFetch(statusFixture, {
      readings: { ...gpuOnlyReadings, "cpu/util.total_pct": 37.4, "cpu/load.1m": 1.21, "cpu/load.5m": 0.98, "cpu/load.15m": 0.8, "cpu/load.cpus": 24 },
      actuators: {},
    });
    render(<Overview />);
    await screen.findByText("input 312 W");
    expect(valueOf("CPU load")).toBe("37%");
    expect(captionOf("CPU load")).toBe("load 1.21 · 0.98 · 0.80 of 24 CPUs");
    expect(gaugeOf("CPU load")?.getAttribute("data-value")).toBe("37");
  });
});

describe("Overview CPU load card, drawn", () => {
  it("draws the load gradient and plots only the busy-percent series it asked for", async () => {
    const readings = { ...gpuOnlyReadings, "cpu/util.total_pct": 37.4, "cpu/load.1m": 1.21, "cpu/load.5m": 0.98, "cpu/load.15m": 0.8, "cpu/load.cpus": 24 };
    const series: Record<string, number[]> = { "cpu/util.total_pct": [20, 30, 40], "cpu/mem.used_pct": [70, 75, 80] };
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      if (url === "/api/history") {
        const keys = (JSON.parse(String(init?.body)) as { keys: string[] }).keys;
        const rows = [0, 1, 2].map((i) => ({ t: i + 1, r: Object.fromEntries(keys.filter((k) => k in series).map((k) => [k, series[k][i]])) }));
        return new Response(JSON.stringify({ ok: true, rows }), { status: 200 });
      }
      if (url.includes("/status")) return new Response(JSON.stringify(statusFixture), { status: 200 });
      if (url.includes("/config")) return new Response(JSON.stringify(CONFIG), { status: 200 });
      return new Response(JSON.stringify({ readings, actuators: {} }), { status: 200 });
    }));
    render(<Overview />);
    await screen.findByText("input 312 W");
    expect([...(gaugeOf("CPU load")?.querySelectorAll("stop") ?? [])].map((s) => [s.getAttribute("offset"), s.getAttribute("stop-color")]))
      .toEqual(GRADIENT.load.map(([o, c]) => [`${o}%`, c]));   // heat shares the colors, not the offsets
    await vi.waitFor(() => {
      const spark = screen.getByRole("img", { name: "CPU load history" }).querySelector('[data-testid="spark"]');
      expect(spark?.getAttribute("data-values")).toBe("[20,30,40]");
      const mem = screen.getByRole("img", { name: "Memory history" }).querySelector('[data-testid="spark"]');
      expect(mem?.getAttribute("data-values")).toBe("[70,75,80]");   // the page asks history for the memory key
    });
  });
});

describe("Overview memory card and GPU VRAM meters", () => {
  it("shows host memory as a card and each card's VRAM in the GPUs panel", async () => {
    overviewFetch(statusFixture, {
      readings: {
        ...gpuOnlyReadings, "cpu/mem.used_gib": 100.4, "cpu/mem.total_gib": 125.2, "cpu/mem.used_pct": 80.2,
        "nvml-gpu/blackwell_vram_used_mib": 22095, "nvml-gpu/blackwell_vram_total_mib": 24467,
        "xe-b70/vram_used_mib": 16328, "xe-b70/vram_total_mib": 32656,
      },
      actuators: {},
    });
    render(<Overview />);
    await screen.findByText("input 312 W");
    expect(valueOf("Memory")).toBe("80%");
    expect(captionOf("Memory")).toBe("100.4 of 125.2 GiB");
    expect(gaugeOf("Memory")?.getAttribute("data-value")).toBe("80");
    const gpus = within(panel("GPUs"));
    expect(gpus.getByText("21.6 of 23.9 GiB")).toBeTruthy();
    expect(gpus.getByText("15.9 of 31.9 GiB")).toBeTruthy();
    expect(gpus.getAllByText("—").length).toBeGreaterThan(0); // Ada has no VRAM readings here
  });
});
