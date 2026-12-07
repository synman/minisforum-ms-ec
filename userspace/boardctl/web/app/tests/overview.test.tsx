// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import Frame from "@/components/Frame";
import Overview from "@/components/Overview";

const nav = vi.hoisted(() => ({ replace: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: nav.replace }) }));
// The Gauge is replaced by a probe that exposes the value and max it was given, so the tests assert exact values.
vi.mock("@mui/x-charts/Gauge", () => ({
  Gauge: (p: { value: number; valueMax: number }) => <div data-testid="gauge" data-value={p.value} data-max={p.valueMax} />,
}));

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

const card = (label: string) => screen.getByText(label).parentElement as HTMLElement;
const valueOf = (label: string) => card(label).querySelector("h5")?.textContent;
const captionOf = (label: string) => card(label).querySelectorAll("span")[1]?.textContent;
const gaugeOf = (label: string) => card(label).querySelector('[data-testid="gauge"]');

describe("Overview", () => {
  it("renders each stat card with a Gauge at its rounded value and max", async () => {
    overviewFetch(statusFixture, { readings: gpuOnlyReadings, actuators: {} });
    render(<Overview />);
    await screen.findByText("312 W");
    expect(valueOf("Board draw")).toBe("80 W");
    expect(captionOf("Board draw")).toBe("of 400 W budget");
    expect(gaugeOf("Board draw")?.getAttribute("data-value")).toBe("80");
    expect(gaugeOf("Board draw")?.getAttribute("data-max")).toBe("400");
    expect(valueOf("CPU package")).toBe("61 °C");
    expect(captionOf("CPU package")).toBe("trip at —");
    expect(gaugeOf("CPU package")?.getAttribute("data-value")).toBe("61");
    expect(gaugeOf("CPU package")?.getAttribute("data-max")).toBe("100");
    expect(valueOf("Hottest GPU")).toBe("52 °C");
    expect(captionOf("Hottest GPU")).toBe("Blackwell");
    expect(gaugeOf("Hottest GPU")?.getAttribute("data-value")).toBe("52");
    expect(gaugeOf("Hottest GPU")?.getAttribute("data-max")).toBe("100");
    expect(valueOf("EcoFlow input")).toBe("312 W");
    expect(captionOf("EcoFlow input")).toBe("battery 84%");
    expect(gaugeOf("EcoFlow input")?.getAttribute("data-value")).toBe("84");
    expect(gaugeOf("EcoFlow input")?.getAttribute("data-max")).toBe("100");
  });

  it("shows split names, whole watts and the exact sum line", async () => {
    overviewFetch(statusFixture, { readings: { ...gpuOnlyReadings, ...fullReadings }, actuators: {} });
    render(<Overview />);
    const split = (await screen.findByText("Power budget split")).parentElement as HTMLElement;
    const table = within(split);
    expect(table.getByText("Blackwell")).toBeTruthy();
    expect(table.getByText("Ada")).toBeTruthy();
    expect(table.getAllByText("CPU PL1")).toHaveLength(1);
    expect(table.getAllByText("CPU PL2")).toHaveLength(1);
    expect(table.getByText("110 W")).toBeTruthy();
    expect(table.getByText("96 W")).toBeTruthy();
    expect(table.getByText("62 W")).toBeTruthy();
    expect(table.getAllByText("71 W")).toHaveLength(2);
    expect(table.getByText("170 W")).toBeTruthy();
    expect(table.getByText("Sum 229 W of 360 W")).toBeTruthy();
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
    await screen.findByText("312 W");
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
    await screen.findByText("312 W");
    expect(valueOf("Board draw")).toBe("80 W");
    expect(captionOf("Board draw")).toBe("of — budget");
    expect(gaugeOf("Board draw")).toBeNull();
  });

  it("a card with no value shows — and no gauge, and nothing throws", async () => {
    overviewFetch({}, { readings: {}, actuators: {} });
    render(<Overview />);
    await screen.findByText("Board draw");
    await vi.waitFor(() => expect(valueOf("EcoFlow input")).toBe("—"));
    for (const label of ["Board draw", "CPU package", "Hottest GPU", "EcoFlow input"]) {
      expect(valueOf(label)).toBe("—");
      expect(gaugeOf(label)).toBeNull();
    }
  });
});
