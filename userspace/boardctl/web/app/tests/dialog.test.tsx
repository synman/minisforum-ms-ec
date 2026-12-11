// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import Overview from "@/components/Overview";
import SetDialog from "@/components/SetDialog";
import { canonicalJson } from "@/lib/board-model";
import { CLOSED_DIALOG, previewText, reduce, type DialogEvent, type DialogInfo, type DialogState } from "@/lib/set-dialog";

afterEach(() => cleanup());

const SEEDS = 200;
const EVENTS_PER_SEED = 100;

function rng(seed: number): () => number {
  let s = seed >>> 0;
  return () => {
    s = (s + 0x6d2b79f5) >>> 0;
    let t = s;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const KEYS = ["ec/pwm1", "nvml-gpu/blackwell_power_limit_w", "cpu-power/pl1_w", "nvml-fan/ada_fan"];
const VALUES = ["", "-", "12", "1x", "999999", "-5", "3.5", "0", "255", "00", " 7", "9007199254740993"];

function randomInfo(r: () => number): DialogInfo {
  const pick = <T,>(xs: T[]): T => xs[Math.floor(r() * xs.length)];
  return {
    now: pick(["0", "40", "—", "123"]),
    stock: pick(["0", "40", "—"]),
    range: pick(["0–255 pwm", "—"]),
    min: pick([null, 0, -10]),
    max: pick([null, 255, 100]),
  };
}

function randomEvent(r: () => number): DialogEvent {
  const pick = <T,>(xs: T[]): T => xs[Math.floor(r() * xs.length)];
  const roll = r();
  if (roll < 0.12) return { type: "open", mode: r() < 0.5 ? "set" : "clear", key: pick(KEYS), info: randomInfo(r) };
  if (roll < 0.35) return { type: "type", value: pick(VALUES) };
  if (roll < 0.45) return { type: "reason", text: "x".repeat(Math.floor(r() * 250)) };
  if (roll < 0.52) return { type: "toggle" };
  if (roll < 0.6) return { type: "cancel" };
  if (roll < 0.75) return { type: "refresh", info: randomInfo(r) };
  return { type: "confirm" };
}

describe("set and clear dialog fuzz (W1, W2)", () => {
  it(`${SEEDS} seeds x ${EVENTS_PER_SEED} events: a write only on Confirm, and the body is the shown JSON`, () => {
    const failingSeeds: number[] = [];
    let writes = 0;
    for (let seed = 0; seed < SEEDS; seed += 1) {
      const r = rng(seed + 1);
      const posted: string[] = []; // the fake bridge's record of writes
      let state: DialogState = CLOSED_DIALOG;
      let bad = false;
      for (let i = 0; i < EVENTS_PER_SEED; i += 1) {
        const ev = randomEvent(r);
        const shown = previewText(state);
        const expectWrite = ev.type === "confirm" && state.open && shown !== null;
        const result = reduce(state, ev);
        state = result.state;
        if (result.effect) posted.push(result.effect.body);
        if (expectWrite) {
          // W2: the write is exactly the preview shown when Confirm was pressed.
          if (!result.effect || result.effect.body !== shown) bad = true;
        } else if (result.effect) {
          // W1: no write without a valid Confirm click.
          bad = true;
        }
      }
      // W1 and W2 over the whole record: every posted body is canonical JSON of its own payload.
      for (const body of posted) {
        if (canonicalJson(JSON.parse(body)) !== body) bad = true;
      }
      writes += posted.length;
      if (bad) failingSeeds.push(seed);
    }
    console.info(`dialog fuzz: ${failingSeeds.length} failing seeds of ${SEEDS}; ${writes} writes recorded`);
    expect(failingSeeds).toEqual([]);
    expect(writes).toBeGreaterThan(0);
  });
});

describe("set dialog rendering", () => {
  it("shows the exact JSON it will send, keeps an out-of-range value, and Confirm emits one event", () => {
    const opened = reduce(CLOSED_DIALOG, {
      type: "open",
      mode: "set",
      key: "ec/pwm1",
      info: { now: "40", stock: "40", range: "0–255 pwm", min: 0, max: 255 },
    }).state;
    const typed = reduce(opened, { type: "type", value: "9999" }).state;
    const onEvent = vi.fn();
    render(<SetDialog state={typed} onEvent={onEvent} />);
    expect(screen.getByLabelText("Will send").textContent).toBe(
      '{"key":"ec/pwm1","op":"set","persist":true,"value":9999}',
    );
    expect(screen.getByText(/Outside the actuator range/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(onEvent).toHaveBeenCalledTimes(1);
    expect(onEvent).toHaveBeenCalledWith({ type: "confirm" });
  });
});

describe("set dialog take-control and persist lines", () => {
  const info = { now: "40", stock: "40", range: "0–255 pwm", min: 0, max: 255, managed: false };
  const TAKE = "Set takes control of ec/pwm1: it is added to manage first.";
  const ON = "Persist on: the value holds until Clear, and a policy curve does not drive it.";
  const OFF = "Persist off: the value is in memory only, and a policy curve on this key takes it back on its next tick.";

  it("shows the take-control line for an unmanaged Set key, and the Persist on line by default", () => {
    const state = reduce(CLOSED_DIALOG, { type: "open", mode: "set", key: "ec/pwm1", info }).state;
    render(<SetDialog state={state} onEvent={vi.fn()} />);
    expect(screen.getByText(TAKE)).toBeTruthy();
    expect(screen.getByText(ON)).toBeTruthy();
    expect(screen.queryByText(OFF)).toBeNull();
  });

  it("switches the Persist line with the toggle", () => {
    const opened = reduce(CLOSED_DIALOG, { type: "open", mode: "set", key: "ec/pwm1", info }).state;
    const off = reduce(opened, { type: "toggle" }).state;
    const { rerender } = render(<SetDialog state={off} onEvent={vi.fn()} />);
    expect(screen.getByText(OFF)).toBeTruthy();
    expect(screen.queryByText(ON)).toBeNull();
    rerender(<SetDialog state={reduce(off, { type: "toggle" }).state} onEvent={vi.fn()} />);
    expect(screen.getByText(ON)).toBeTruthy();
    expect(screen.queryByText(OFF)).toBeNull();
  });

  it("shows neither the take-control nor the Persist line for a Clear", () => {
    const state = reduce(CLOSED_DIALOG, { type: "open", mode: "clear", key: "ec/pwm1", info }).state;
    render(<SetDialog state={state} onEvent={vi.fn()} />);
    expect(screen.queryByText(TAKE)).toBeNull();
    expect(screen.queryByText(ON)).toBeNull();
    expect(screen.queryByText(OFF)).toBeNull();
  });
});

describe("mounted Overview (W1)", () => {
  const STATUS = { plugins: {}, budget: { state: "on", split: {} }, requests: {}, tripped: null };
  const LIST = {
    readings: {},
    actuators: {
      "nvml-gpu/blackwell_power_limit_w": { value: 110, min: 50, max: 110, unit: "W", floor: 110, owner: "ultra" },
    },
  };

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("shows temperatures in °C, and stale when the list poll fails while status answers", async () => {
    const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (url === "/api/board/status") return json(STATUS);
        if (url === "/api/board/list") return json({ ok: false, error: "bridge down" }, 502);
        return new Response("", { status: 404 });
      }),
    );
    render(<Overview />);
    expect(await screen.findByText("stale")).toBeTruthy();
    cleanup();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => (url === "/api/board/status" ? json(STATUS) : json({ ...LIST, readings: { "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4": 51 } }))),
    );
    render(<Overview />);
    expect((await screen.findAllByText("51 °C")).length).toBeGreaterThan(0);
    expect(screen.queryByText("stale")).toBeNull();
  });

  it("posts exactly once per Confirm click, through the real component", async () => {
    const writes: string[] = [];
    const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200 });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: { body?: string }) => {
        if (url === "/api/board/status") return json(STATUS);
        if (url === "/api/board/list") return json(LIST);
        if (url === "/api/board/write") {
          writes.push(init?.body ?? "");
          return json({ ok: true });
        }
        return new Response("", { status: 404 });
      }),
    );
    render(<Overview />);
    fireEvent.click(await screen.findByRole("button", { name: "all" }));
    const row = (await screen.findByText("nvml-gpu/blackwell_power_limit_w")).closest('[role="row"]') as HTMLElement;
    fireEvent.click(within(row).getByRole("button", { name: "Set" }));
    fireEvent.change(screen.getByLabelText("Value"), { target: { value: "75" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(writes).toHaveLength(1));
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(writes).toHaveLength(1);
    expect(JSON.parse(writes[0])).toEqual({
      key: "nvml-gpu/blackwell_power_limit_w",
      op: "set",
      persist: true,
      value: 75,
    });
  });
});
