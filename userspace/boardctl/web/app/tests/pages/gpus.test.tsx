// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import Gpus from "@/components/views/Gpus";
import { GPU_CARDS, gpuCard } from "@/lib/pages-model";
import { SNAP_LIST, SNAP_STATUS } from "../fixtures/snap";
import { ROUTES, serve } from "./fixtures";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("page table: one test per row", () => {
  it("GPUs on the live snapshot: three rich cards", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Gpus />);
    const bwGroup = await screen.findByRole("group", { name: "Blackwell" });
    const bw = within(bwGroup);
    expect(bw.getByText("360 MHz of 3,090 MHz")).toBeTruthy();
    expect(bw.getByText("405 MHz")).toBeTruthy();
    expect(bw.getByText("gfx +180 MHz")).toBeTruthy();
    expect(bw.getByText("mem +4,198 MHz")).toBeTruthy();
    expect(bw.getByText("P0=P2")).toBeTruthy();
    expect(bw.getByText("states 2/2")).toBeTruthy();
    expect(bw.getByText("GPU 31 °C")).toBeTruthy();
    expect(bw.getByLabelText("Blackwell power").getAttribute("data-value")).toBe("9");
    expect(bw.getByLabelText("Blackwell power").getAttribute("data-max")).toBe("110");
    expect(bw.getByLabelText("Blackwell temperature").getAttribute("data-value")).toBe("31");
    expect(bw.getByText("30%")).toBeTruthy();
    expect(bw.getByText("firmware")).toBeTruthy();
    expect(bw.getByRole("img", { name: "floor 30%" })).toBeTruthy();
    expect(getComputedStyle(bwGroup.firstElementChild as HTMLElement).backgroundImage).toContain("#9B8CFF");

    const ada = within(screen.getByRole("group", { name: "Ada" }));
    expect(ada.getByText("210 MHz of 3,105 MHz")).toBeTruthy();
    expect(ada.getByLabelText("Ada power").getAttribute("data-value")).toBe("6");
    expect(ada.getByLabelText("Ada power").getAttribute("data-max")).toBe("80");
    expect(ada.getByText("38%")).toBeTruthy();

    const b70 = within(screen.getByRole("group", { name: "B70" }));
    expect(b70.getByText("0 MHz of 2,800 MHz")).toBeTruthy();
    expect(b70.getByText("cap 275 W · draw not published")).toBeTruthy();
    expect(b70.queryByLabelText("B70 power")).toBeNull();
    expect(b70.getByLabelText("B70 busy").getAttribute("data-value")).toBe("0");
    expect(b70.getByText("1,035 rpm · 20%")).toBeTruthy();
    expect(b70.getByText("pkg 28 °C")).toBeTruthy();
    expect(b70.getByText("VRAM 30 °C")).toBeTruthy();
    expect(b70.queryByText("utilization")).toBeNull();
    expect(bw.getByText("utilization")).toBeTruthy();
  });

  it("GPUs: the B70 overclock keys are collapsed and reachable", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Gpus />);
    await screen.findByRole("group", { name: "B70" });
    expect(screen.queryByText(/xe-b70-oc\//)).toBeNull();
    expect(screen.getByText("B70 overclock table · 88 keys")).toBeTruthy();
    fireEvent.click(screen.getByText("B70 overclock table · 88 keys"));
    expect(await screen.findByText((_, el) => el?.tagName === "TD" && el.textContent === "xe-b70-oc/mem_speed_mbps")).toBeTruthy();
    expect(await screen.findByText("xe-b70-oc/vf0_mv")).toBeTruthy();
    expect(screen.getByText("No values are published. The xe-b70-oc plugin is off.")).toBeTruthy();
    const tempRow = (await screen.findByText("temp_limit_c")).closest("tr");
    fireEvent.click(within(tempRow as HTMLElement).getByRole("button", { name: "Set" }));
    expect(await screen.findByText("Set xe-b70-oc/temp_limit_c")).toBeTruthy();
    expect(screen.queryByTestId("line")).toBeNull();
  });

  it("GPUs: a card with no readings shows — and no gauge, and the fan never reads n/a", async () => {
    serve({ ...ROUTES, "/api/board/list": { readings: {}, actuators: {} } }, []);
    render(<Gpus />);
    await screen.findByRole("group", { name: "Blackwell" });
    expect(screen.getByRole("group", { name: "Ada" })).toBeTruthy();
    expect(screen.getByRole("group", { name: "B70" })).toBeTruthy();
    expect(screen.queryByText("n/a")).toBeNull();
    expect(screen.queryAllByTestId("gauge")).toHaveLength(0);
    expect(screen.queryByText(/B70 overclock table/)).toBeNull();
  });

  it("GPUs: the differ flag reads P0≠P2 when the states differ", async () => {
    const list = { ...SNAP_LIST, readings: { ...SNAP_LIST.readings, "nvml-gpu/ada_offset_states_differ": 3 } };
    serve({ ...ROUTES, "/api/board/list": list, "/api/board/status": SNAP_STATUS }, []);
    render(<Gpus />);
    const ada = within(await screen.findByRole("group", { name: "Ada" }));
    expect(ada.getByText("P0≠P2")).toBeTruthy();
  });

  it("GPUs: a stopped B70 fan does not spin", async () => {
    const list = { ...SNAP_LIST, readings: { ...SNAP_LIST.readings, "xe-b70/fan_rpm": 0 } };
    serve({ ...ROUTES, "/api/board/list": list, "/api/board/status": SNAP_STATUS }, []);
    render(<Gpus />);
    const b70 = await screen.findByRole("group", { name: "B70" });
    expect(b70.querySelector('[data-spinning="false"]')).not.toBeNull();
    expect(b70.querySelector('[data-spinning="true"]')).toBeNull();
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
});

describe("GPUs loading and stale states", () => {
  it("GPUs: shows a loading block until the first list reply", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<Gpus />);
    expect(screen.getAllByLabelText("loading")).toHaveLength(3);
  });

  it("GPUs: a failed status poll marks the page stale and keeps the cards", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/board/status") throw new Error("down");
      return new Response(JSON.stringify(url === "/api/board/list" ? SNAP_LIST : {}), { status: 200 });
    }));
    render(<Gpus />);
    expect(await screen.findByText("stale")).toBeTruthy();
    expect(screen.getByRole("group", { name: "Blackwell" })).toBeTruthy();
    const dim = screen.getByRole("group", { name: "Blackwell" }).closest(".MuiGrid-container")?.parentElement;
    expect(getComputedStyle(dim as HTMLElement).opacity).toBe("0.55");
  });
});

describe("B70 voltage curve", () => {
  it("GPUs: the voltage curve is drawn once one VF point is published", async () => {
    const vf0 = SNAP_LIST.actuators["xe-b70-oc/vf0_mv"];
    const actuators = { ...SNAP_LIST.actuators, "xe-b70-oc/vf0_mv": { ...vf0, value: 800 } };
    serve({ ...ROUTES, "/api/board/list": { ...SNAP_LIST, actuators }, "/api/board/status": SNAP_STATUS }, []);
    render(<Gpus />);
    await screen.findByRole("group", { name: "B70" });
    fireEvent.click(screen.getByText("B70 overclock table · 88 keys"));
    expect(await screen.findByTestId("line")).toBeTruthy();
    expect(screen.queryByText("No values are published. The xe-b70-oc plugin is off.")).toBeNull();
  });
});
