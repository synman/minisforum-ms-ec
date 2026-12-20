// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import Cpu from "@/components/views/Cpu";
import Ecoflow from "@/components/views/Ecoflow";
import { SNAP_LIST, SNAP_STATUS } from "../fixtures/snap";
import { COLOR, GRADIENT, tempBand, tint } from "@/lib/tokens";
import { ROUTES, serve } from "./fixtures";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("page table: one test per row", () => {
  it("CPU on the live snapshot", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Cpu />);
    const temp = within(await screen.findByRole("group", { name: "Package temperature" }));
    expect(temp.getByTestId("stat-value").textContent).toBe("44 °C");
    expect(temp.getByTestId("stat-caption").textContent).toBe("hottest core 44 °C · no trip point published");
    const power = within(screen.getByRole("group", { name: "Package power" }));
    expect(power.getByTestId("stat-value").textContent).toBe("20 W");
    expect(power.getByTestId("stat-caption").textContent).toBe("PL1 100 W · PL2 170 W");
    expect(power.getByLabelText("Package power").getAttribute("data-value")).toBe("20");
    expect(power.getByLabelText("Package power").getAttribute("data-max")).toBe("170");
    const freq = within(screen.getByRole("group", { name: "Peak frequency" }));
    expect(freq.getByTestId("stat-value").textContent).toBe("4,843 MHz");
    expect(freq.getByTestId("stat-caption").textContent).toBe("11 of 24 cores above idle");
    const throttle = within(screen.getByRole("group", { name: "Throttle events" }));
    expect(throttle.getByTestId("stat-value").textContent).toBe("125");
    expect(throttle.getByTestId("stat-caption").textContent).toBe("package · 306 core");

    const bar = JSON.parse(screen.getByTestId("bar").getAttribute("data-x") ?? "[]") as string[];
    expect(bar).toEqual(Array.from({ length: 24 }, (_, i) => String(i)));
    const series = JSON.parse(screen.getByTestId("bar").getAttribute("data-series") ?? "[]") as { data: number[] }[];
    expect(series[0].data.slice(0, 4)).toEqual([3691, 4843, 3273, 4568]);
    expect(screen.getAllByRole("img", { name: /^core \d+ \d+ °C$/ })).toHaveLength(24);
    expect(screen.getByTestId("bar").getAttribute("data-ymax")).toBe("5500");
    expect(JSON.parse(screen.getByTestId("bar").getAttribute("data-colormap") ?? "null")).toEqual({
      type: "piecewise", thresholds: [1000, 3000, 4500], colors: [COLOR.idle, COLOR.blue, COLOR.cyan, COLOR.violet],
    });
    for (const band of ["< 45", "45–59", "60–74", "75–84", "≥ 85"]) expect(screen.getByText(band)).toBeTruthy();
    const cell = screen.getAllByRole("img", { name: /^core \d+ \d+ °C$/ })[0];
    const value = Number(/(\d+) °C$/.exec(cell.getAttribute("aria-label") ?? "")?.[1]);
    expect(getComputedStyle(cell).backgroundColor).toBe(tint(tempBand(value).color, 0.22));
    expect(screen.queryByText(/trip at/)).toBeNull();
    expect(screen.getByText("EC CPU 49 °C")).toBeTruthy();
    expect(screen.getByText("NVMe0 30 °C")).toBeTruthy();
    expect(screen.getByText("DIMM 1 36 °C")).toBeTruthy();
    expect(screen.getByText("NIC 55 °C")).toBeTruthy();
  });

  it("CPU: whole units and no ec/temp_cpu caption", async () => {
    serve({ ...ROUTES, "/api/board/list": { actuators: {}, readings: { "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4": 61.6, "cpu/rapl.package-0.power_w": 38.4 } } }, []);
    render(<Cpu />);
    expect(await screen.findByText("62 °C")).toBeTruthy();
    expect(screen.getByText("38 W")).toBeTruthy();
    expect(screen.queryByText("ec/temp_cpu")).toBeNull();
  });

  it("EcoFlow on the live snapshot", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Ecoflow />);
    const battery = within(await screen.findByRole("group", { name: "Battery" }));
    expect(battery.getByTestId("stat-value").textContent).toBe("98%");
    expect(battery.getByTestId("stat-caption").textContent).toBe("reserve 60% · min 15%");
    expect(battery.getByLabelText("Battery").getAttribute("data-value")).toBe("98");
    const input = within(screen.getByRole("group", { name: "Input" }));
    expect(input.getByTestId("stat-value").textContent).toBe("59 W");
    expect(input.getByTestId("stat-caption").textContent).toBe("AC 67 W · solar 0 W");
    expect(within(screen.getByRole("group", { name: "Output" })).getByTestId("stat-value").textContent).toBe("59 W");
    expect(within(screen.getByRole("group", { name: "Runtime" })).getByTestId("stat-value").textContent).toBe("98 h 59 min");
    expect(screen.getByTestId("pie").getAttribute("data-series")).toBe(
      JSON.stringify([{ label: "AC", value: 67 }, { label: "Solar", value: 0 }]),
    );
    expect(screen.getByRole("img", { name: "min discharge 15%" })).toBeTruthy();
    expect(screen.getByRole("img", { name: "backup reserve 60%" })).toBeTruthy();
    expect(screen.getByRole("img", { name: "max charge 100%" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Charge limits" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Timeouts" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Switches" })).toBeTruthy();
    expect(screen.getByText("X-Boost")).toBeTruthy();
    expect(screen.getByText("DC output off")).toBeTruthy();
    const xboost = screen.getByText((_, el) => el?.tagName === "TD" && el.textContent === "ecoflow/xboost").closest("tr");
    expect(within(xboost as HTMLElement).getByText("on")).toBeTruthy();
  });

  it("EcoFlow: whole numbers, — when missing", async () => {
    serve({ ...ROUTES, "/api/board/list": { actuators: {}, readings: { "ecoflow/input_watts": 123.6, "ecoflow/soc_percent": 55.2 } } }, []);
    render(<Ecoflow />);
    expect(within(await screen.findByRole("group", { name: "Input" })).getByTestId("stat-value").textContent).toBe("124 W");
    expect(within(screen.getByRole("group", { name: "Battery" })).getByTestId("stat-value").textContent).toBe("55%");
    cleanup();
    serve({ ...ROUTES, "/api/board/list": { actuators: {}, readings: {} } }, []);
    render(<Ecoflow />);
    await screen.findByText("no input power");
    const values = screen.getAllByTestId("stat-value");
    expect(values).toHaveLength(4);
    for (const v of values) expect(v.textContent).toBe("—");
    expect(screen.queryByTestId("gauge")).toBeNull();
    expect(screen.queryByTestId("pie")).toBeNull();
  });
});

describe("CPU and EcoFlow loading and stale states", () => {
  it("CPU: shows a loading block until the first list reply", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<Cpu />);
    // Six cards (Memory added), and six panels: Per-CPU load, Frequency by core, Core temperatures, System temperatures, PL1 and PL2, Frequency controls.
    expect(screen.getAllByLabelText("loading")).toHaveLength(12);
  });

  it("CPU: a failed status poll marks the page stale and dims the cards", async () => {
    stubStatusDown();
    render(<Cpu />);
    expect(await screen.findByText("stale")).toBeTruthy();
    const dim = screen.getByRole("group", { name: "Package temperature" }).closest(".MuiGrid-container")?.parentElement;
    expect(getComputedStyle(dim as HTMLElement).opacity).toBe("0.55");
  });

  it("EcoFlow: shows a loading block until the first list reply", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<Ecoflow />);
    expect(screen.getAllByLabelText("loading")).toHaveLength(7);
  });

  it("EcoFlow: a failed status poll marks the page stale and dims the cards", async () => {
    stubStatusDown();
    render(<Ecoflow />);
    expect(await screen.findByText("stale")).toBeTruthy();
    const dim = screen.getByRole("group", { name: "Battery" }).closest(".MuiGrid-container")?.parentElement;
    expect(getComputedStyle(dim as HTMLElement).opacity).toBe("0.55");
  });
});

/** A cpu-freq list with two policies: the four global keys and each per-policy pattern for N = 0 and 1. */
function freqList(policies: number[] = [0, 1]) {
  const row = { unit: "", min: 0, max: 100, safe: 0, value: 1, floor: 0 };
  const globals = ["max_perf_pct", "min_perf_pct", "no_turbo", "hwp_dynamic_boost"].map((k) => `cpu-freq/${k}`);
  const per = policies.flatMap((n) => ["max_mhz", "min_mhz", "governor", "epp", "epp_raw"].map((p) => `cpu-freq/policy${n}_${p}`));
  return { actuators: Object.fromEntries([...globals, ...per].map((k) => [k, row])), readings: {} };
}

/** A config whose active profile holds one cpu-power curve, so the CPU curves section has a row. */
const CPU_CONFIG = {
  doc: { clients: { policy: { profile: "quiet", profiles: { quiet: { "cpu-power/pl1_w": { input: "cpu/rapl.package-0.power_w", points: [[40, 100], [80, 60]] } } } } } },
  expect: "sig-1",
};

describe("CPU and EcoFlow curve and control placement", () => {
  it("CPU limit and MMIO rows have a Curve button that opens the dialog for that key", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Cpu />);
    for (const key of ["cpu-power/pl1_w", "cpu-power-mmio/mmio_pl1_w"]) {
      const row = (await screen.findByTitle(key)).closest("tr") as HTMLElement;
      fireEvent.click(within(row).getByRole("button", { name: /^(View|Edit) curve$/ }));
      expect(await screen.findByText(`Curve: ${key}`)).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "Close" }));
      await waitFor(() => expect(screen.queryByText(`Curve: ${key}`)).toBeNull());
    }
  });

  it("CPU frequency controls: the four global rows have Set, Clear and Curve", async () => {
    serve({ ...ROUTES, "/api/board/list": freqList(), "/api/board/status": SNAP_STATUS }, []);
    render(<Cpu />);
    for (const g of ["max_perf_pct", "min_perf_pct", "no_turbo", "hwp_dynamic_boost"]) {
      const row = (await screen.findByTitle(`cpu-freq/${g}`)).closest("tr") as HTMLElement;
      for (const name of ["Set", "Clear", /^(View|Edit) curve$/]) expect(within(row).getByRole("button", { name })).toBeTruthy();
    }
  });

  it("CPU frequency controls: one accordion per pattern, with the key count of the policies present", async () => {
    serve({ ...ROUTES, "/api/board/list": freqList(), "/api/board/status": SNAP_STATUS }, []);
    render(<Cpu />);
    for (const pattern of ["policy<N>_max_mhz", "policy<N>_min_mhz", "policy<N>_governor", "policy<N>_epp", "policy<N>_epp_raw"]) {
      expect(await screen.findByText(`${pattern} · 2 keys`)).toBeTruthy();
    }
    // Keys of one pattern sit in N order.
    const epp = screen.getAllByTitle(/^cpu-freq\/policy\d+_epp$/).map((el) => el.getAttribute("title"));
    expect(epp).toEqual(["cpu-freq/policy0_epp", "cpu-freq/policy1_epp"]);
    const row = screen.getByTitle("cpu-freq/policy1_epp").closest("tr") as HTMLElement;
    // The accordion is collapsed, so its controls are hidden to the accessibility tree; the Curve button is still mounted.
    expect(Array.from(row.querySelectorAll("button")).map((b) => b.textContent)).toEqual(["Set", "Clear", expect.stringMatching(/^(View|Edit) curve$/)]);
  });

  it("CPU frequency controls: a pattern's keys come in policy-number order, not list order", async () => {
    // The list names policy10 before policy2, so only a sort by N puts policy2 first.
    serve({ ...ROUTES, "/api/board/list": freqList([10, 2]), "/api/board/status": SNAP_STATUS }, []);
    render(<Cpu />);
    await screen.findByText("policy<N>_epp · 2 keys");
    const epp = screen.getAllByTitle(/^cpu-freq\/policy\d+_epp$/).map((el) => el.getAttribute("title"));
    expect(epp).toEqual(["cpu-freq/policy2_epp", "cpu-freq/policy10_epp"]);
  });

  it("CPU: a refused Set shows its notice in the error colour", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, [], { ok: false, error: "refused" });
    render(<Cpu />);
    const row = (await screen.findByTitle("cpu-power/pl1_w")).closest("tr") as HTMLElement;
    fireEvent.click(within(row).getByRole("button", { name: "Set" }));
    fireEvent.change(await screen.findByRole("textbox", { name: "Value" }), { target: { value: "150" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(await screen.findByText(/^Not sent: /)).toBeTruthy();
    expect(document.querySelector(".MuiAlert-colorError")).not.toBeNull();
    expect(document.querySelector(".MuiAlert-colorSuccess")).toBeNull();
  });

  it("CPU: a saved curve reloads the config", async () => {
    const fn = serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS, "/api/board/config": CPU_CONFIG }, []);
    render(<Cpu />);
    const row = (await screen.findByTitle("cpu-power/pl1_w")).closest("tr") as HTMLElement;
    fireEvent.click(within(row).getByRole("button", { name: /^(View|Edit) curve$/ }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Edit" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Preview" }));
    const configReads = () => fn.mock.calls.filter((c) => String(c[0]) === "/api/board/config").length;
    const before = configReads();
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("cpu-power/pl1_w: curve saved.")).toBeTruthy();
    expect(configReads()).toBeGreaterThan(before);
  });

  it("CPU curves section lists a cpu-power curve from the active profile", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS, "/api/board/config": CPU_CONFIG }, []);
    render(<Cpu />);
    expect(await screen.findByText("CPU curves")).toBeTruthy();
    expect(screen.getByText("cpu-power/pl1_w", { selector: "p" })).toBeTruthy();
  });

  it("EcoFlow rows have a Curve button that opens the dialog", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Ecoflow />);
    const row = (await screen.findByTitle("ecoflow/xboost")).closest("tr") as HTMLElement;
    fireEvent.click(within(row).getByRole("button", { name: /^(View|Edit) curve$/ }));
    expect(await screen.findByText("Curve: ecoflow/xboost")).toBeTruthy();
  });

  it("EcoFlow curves section renders", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Ecoflow />);
    expect(await screen.findByText("EcoFlow curves")).toBeTruthy();
  });

  it("EcoFlow curves section lists its own ecoflow/ curve and no other page's curve", async () => {
    const config = {
      doc: { clients: { policy: { profile: "quiet", profiles: { quiet: {
        "ecoflow/xboost": { input: "ecoflow/soc_percent", points: [[20, 0], [80, 1]] },
        "ec/pwm1": { input: "ec/temp_board2", points: [[30, 0], [60, 121]] },
      } } } } },
      expect: "sig-1",
    };
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS, "/api/board/config": config }, []);
    render(<Ecoflow />);
    expect(await screen.findByText("ecoflow/xboost", { selector: "p" })).toBeTruthy();
    expect(screen.queryByText("ec/pwm1", { selector: "p" })).toBeNull();
  });
});

/** The status route fails; the list route answers with the live snapshot. */
function stubStatusDown() {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/api/board/status") throw new Error("down");
    return new Response(JSON.stringify(url === "/api/board/list" ? SNAP_LIST : {}), { status: 200 });
  }));
}

/** The CPU page's list with the new load readings: four logical CPUs and a 24-CPU count. */
const LOADED = {
  ...SNAP_LIST,
  readings: {
    ...SNAP_LIST.readings,
    "cpu/util.total_pct": 37.4, "cpu/load.1m": 1.21, "cpu/load.5m": 0.98, "cpu/load.15m": 0.8, "cpu/load.cpus": 24,
    "cpu/util.cpu0_pct": 10, "cpu/util.cpu1_pct": 60, "cpu/util.cpu2_pct": 90, "cpu/util.cpu3_pct": 30,
  },
};

describe("CPU load card and per-CPU panel", () => {
  it("the CPU page shows CPU load with the percent and the caption", async () => {
    serve({ ...ROUTES, "/api/board/list": LOADED, "/api/board/status": SNAP_STATUS }, []);
    render(<Cpu />);
    const load = within(await screen.findByRole("group", { name: "CPU load" }));
    expect(load.getByTestId("stat-value").textContent).toBe("37%");
    expect(load.getByTestId("stat-caption").textContent).toBe("load 1.21 · 0.98 · 0.80 of 24 CPUs");
  });

  it("the Per-CPU load panel shows one meter per CPU in the fixture", async () => {
    serve({ ...ROUTES, "/api/board/list": LOADED, "/api/board/status": SNAP_STATUS }, []);
    render(<Cpu />);
    const panel = (await screen.findByRole("heading", { name: "Per-CPU load" })).closest(".MuiCard-root") as HTMLElement;
    const meters = within(panel).getAllByRole("progressbar");
    expect(meters.map((m) => m.getAttribute("aria-label"))).toEqual(["CPU 0", "CPU 1", "CPU 2", "CPU 3"]);
    expect(within(panel).getByText("90%")).toBeTruthy();
  });

  it("the Per-CPU load panel says so when no util.cpu key is reported", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Cpu />);
    expect(await screen.findByText("No per-CPU load reported")).toBeTruthy();
  });
});

/** Serves the routes, and /api/history with rows holding only the keys the page asked for. */
function serveWithHistory(routes: Record<string, unknown>, series: Record<string, number[]>) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url === "/api/history") {
      const keys = (JSON.parse(String(init?.body)) as { keys: string[] }).keys;
      const n = Math.max(...Object.values(series).map((v) => v.length));
      const rows = Array.from({ length: n }, (_, i) => ({
        t: i + 1, r: Object.fromEntries(keys.filter((k) => k in series).map((k) => [k, series[k][i]])),
      }));
      return new Response(JSON.stringify({ ok: true, rows }), { status: 200 });
    }
    return new Response(JSON.stringify(routes[url] ?? {}), { status: 200 });
  }));
}

describe("CPU page load card and meters, drawn", () => {
  it("the CPU load card draws its gauge and plots the busy-percent history", async () => {
    serveWithHistory({ ...ROUTES, "/api/board/list": LOADED, "/api/board/status": SNAP_STATUS },
      { "cpu/util.total_pct": [20, 30, 40], "cpu/mem.used_pct": [70, 75, 80] });
    render(<Cpu />);
    const load = within(await screen.findByRole("group", { name: "CPU load" }));
    expect(load.getByTestId("gauge").getAttribute("data-value")).toBe("37");
    expect([...load.getByTestId("gauge").querySelectorAll("stop")].map((s) => [s.getAttribute("offset"), s.getAttribute("stop-color")]))
      .toEqual(GRADIENT.load.map(([o, c]) => [`${o}%`, c]));   // heat shares the colors, not the offsets
    await waitFor(() => {
      const spark = screen.getByRole("img", { name: "CPU load history" }).querySelector('[data-testid="spark"]');
      expect(spark?.getAttribute("data-values")).toBe("[20,30,40]");
      const mem = screen.getByRole("img", { name: "Memory history" }).querySelector('[data-testid="spark"]');
      expect(mem?.getAttribute("data-values")).toBe("[70,75,80]");   // the page asks history for the memory key
    });
  });

  it("each per-CPU meter fills to that CPU's busy percent", async () => {
    serve({ ...ROUTES, "/api/board/list": LOADED, "/api/board/status": SNAP_STATUS }, []);
    render(<Cpu />);
    const panel = (await screen.findByRole("heading", { name: "Per-CPU load" })).closest(".MuiCard-root") as HTMLElement;
    const now = within(panel).getAllByRole("progressbar").map((m) => m.getAttribute("aria-valuenow"));
    expect(now).toEqual(["10", "60", "90", "30"]);
  });
});
