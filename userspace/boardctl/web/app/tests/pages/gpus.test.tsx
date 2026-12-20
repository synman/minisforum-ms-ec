// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import Gpus from "@/components/views/Gpus";
import { GPU_CARDS, gpuCard } from "@/lib/pages-model";
import { SNAP_LIST, SNAP_STATUS } from "../fixtures/snap";
import { ROUTES, serve } from "./fixtures";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

/** The text of one card section: its overline heading plus its content. */
const sectionText = (group: HTMLElement, name: string) =>
  within(group).getAllByTestId("gpu-section").find((el) => el.textContent === name)?.parentElement?.textContent;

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
    expect(bw.getByText("outside boardctl: rtx-fan-curve.service")).toBeTruthy();
    expect(bw.getByRole("img", { name: "floor 30%" })).toBeTruthy();

    const ada = within(screen.getByRole("group", { name: "Ada" }));
    expect(ada.getByText("210 MHz of 3,105 MHz")).toBeTruthy();
    expect(ada.getByLabelText("Ada power").getAttribute("data-value")).toBe("6");
    expect(ada.getByLabelText("Ada power").getAttribute("data-max")).toBe("80");
    expect(ada.getByText("38%")).toBeTruthy();

    const b70 = within(screen.getByRole("group", { name: "B70" }));
    expect(b70.getByText("0 MHz of 2,800 MHz")).toBeTruthy();
    expect(b70.getByText("cap 275 W · draw not published")).toBeTruthy();
    expect(b70.queryByLabelText("B70 power")).toBeNull();
    expect(b70.getByText("utilization")).toBeTruthy();
    expect(b70.getByText("0% · idle")).toBeTruthy();
    expect(b70.getByText("1,035 rpm · 20%")).toBeTruthy();
    expect(b70.getByText("pkg 28 °C")).toBeTruthy();
    expect(b70.getByText("VRAM 30 °C")).toBeTruthy();
    expect(bw.getByText("utilization")).toBeTruthy();
    expect(bw.getByText("utilization").parentElement?.textContent).toBe("utilization0%");
    expect(sectionText(bwGroup, "Offsets")).toContain("gfx +180 MHz");
  });

  it("GPUs: the B70 Offsets section reads — because the card has no offsets", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Gpus />);
    const b70 = await screen.findByRole("group", { name: "B70" });
    expect(sectionText(b70, "Offsets")).toBe("Offsets—");
  });

  it("GPUs: each card lists its limits as stacked rows, never an eight-column table", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Gpus />);
    for (const name of ["Blackwell", "Ada", "B70"]) {
      const card = await screen.findByRole("group", { name });
      expect(card.querySelectorAll("[data-actuator-row]").length).toBeGreaterThan(0);
      expect(within(card).queryByRole("table")).toBeNull();
    }
  });

  it("GPUs: the overclock summary reads applied VRAM — with no unit when the reading is absent", async () => {
    const readings: Record<string, unknown> = { ...SNAP_LIST.readings };
    delete readings["hwmon-ro/xe_oc.0000:89:00.0.freq1"];
    serve({ ...ROUTES, "/api/board/list": { ...SNAP_LIST, readings }, "/api/board/status": SNAP_STATUS }, []);
    render(<Gpus />);
    const b70 = within(await screen.findByRole("group", { name: "B70" }));
    expect(b70.getByText("applied VRAM — · 88 keys")).toBeTruthy();
    expect(b70.queryByText(/applied VRAM .* MHz/)).toBeNull();
  });

  it("GPUs: each card's sections run in the same order, B70 ends in Overclock", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Gpus />);
    const names = async (card: string) => {
      const group = await screen.findByRole("group", { name: card });
      return within(group).getAllByTestId("gpu-section").map((el) => el.textContent);
    };
    expect(await names("Blackwell")).toEqual(["Gauges", "Clocks", "Fan", "Offsets", "History", "Limits", "VBIOS"]);
    expect(await names("Ada")).toEqual(["Gauges", "Clocks", "Fan", "Offsets", "History", "Limits", "VBIOS"]);
    expect(await names("B70")).toEqual(["Gauges", "Clocks", "Fan", "Offsets", "History", "Limits", "Overclock"]);
  });

  it("GPUs: the B70 mem clock row keeps its row and reads —", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Gpus />);
    const b70 = within(await screen.findByRole("group", { name: "B70" }));
    expect(b70.getByText("mem clock").parentElement?.textContent).toBe("mem clock—");
  });

  it("GPUs: each card has a VRAM row, in GiB when the readings are there and — when not", async () => {
    const readings = { ...(SNAP_LIST as { readings: Record<string, unknown> }).readings,
      "nvml-gpu/ada_vram_used_mib": 10240, "nvml-gpu/ada_vram_total_mib": 20480 };
    serve({ ...ROUTES, "/api/board/list": { ...SNAP_LIST, readings }, "/api/board/status": SNAP_STATUS }, []);
    render(<Gpus />);
    const ada = within(await screen.findByRole("group", { name: "Ada" }));
    expect(ada.getByText("VRAM").parentElement?.textContent).toBe("VRAM10.0 of 20.0 GiB");
    const b70 = within(await screen.findByRole("group", { name: "B70" }));
    expect(b70.getByText("VRAM").parentElement?.textContent).toBe("VRAM—");
  });

  it("GPUs: the B70 second gauge is its package temperature", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Gpus />);
    const b70 = within(await screen.findByRole("group", { name: "B70" }));
    expect(b70.getByLabelText("B70 temperature").getAttribute("data-value")).toBe("28");
    expect(b70.getByLabelText("B70 temperature").getAttribute("data-max")).toBe("100");
    expect(b70.queryByLabelText("B70 busy")).toBeNull();
  });

  it("GPUs: the B70 overclock sits inside its card, collapsed, with the applied VRAM clock", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Gpus />);
    const b70 = within(await screen.findByRole("group", { name: "B70" }));
    expect(screen.queryByText(/xe-b70-oc\//)).toBeNull();
    expect(b70.getByText("applied VRAM 2625 MHz · 88 keys")).toBeTruthy();
    fireEvent.click(b70.getByText("applied VRAM 2625 MHz · 88 keys"));
    expect((await screen.findByTitle("xe-b70-oc/mem_speed_mbps")).textContent).toBe("mem_speed_mbps");
    expect(await screen.findByText("xe-b70-oc/vf0_mv")).toBeTruthy();
    expect(screen.getByText("No values are published. The xe-b70-oc plugin is off.")).toBeTruthy();
    const tempRow = (await screen.findByText("temp_limit_c")).closest("[data-actuator-row]");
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
    expect(screen.queryByText(/applied VRAM/)).toBeNull();
    expect(sectionText(screen.getByRole("group", { name: "Blackwell" }), "VBIOS")).toBe("VBIOS—");
    expect(sectionText(screen.getByRole("group", { name: "B70" }), "Offsets")).toBe("Offsets—");
    expect(sectionText(screen.getByRole("group", { name: "B70" }), "Overclock")).toBe("Overclock—");
  });

  it("GPUs: each row's key carries the full key as its title", async () => {
    serve({ ...ROUTES, "/api/board/list": SNAP_LIST, "/api/board/status": SNAP_STATUS }, []);
    render(<Gpus />);
    await screen.findByRole("group", { name: "B70" });
    fireEvent.click(screen.getByText(/applied VRAM/));
    const keyCell = await screen.findByText("mem_speed_mbps");
    expect(keyCell.getAttribute("title")).toBe("xe-b70-oc/mem_speed_mbps");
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
    const group = screen.getByRole("group", { name: "Blackwell" });
    expect(group).toBeTruthy();
    const dim = group.parentElement?.parentElement as HTMLElement;
    expect(getComputedStyle(dim).opacity).toBe("0.55");
  });
});

describe("B70 voltage curve", () => {
  it("GPUs: the voltage curve is drawn once one VF point is published", async () => {
    const vf0 = SNAP_LIST.actuators["xe-b70-oc/vf0_mv"];
    const actuators = { ...SNAP_LIST.actuators, "xe-b70-oc/vf0_mv": { ...vf0, value: 800 } };
    serve({ ...ROUTES, "/api/board/list": { ...SNAP_LIST, actuators }, "/api/board/status": SNAP_STATUS }, []);
    render(<Gpus />);
    await screen.findByRole("group", { name: "B70" });
    fireEvent.click(screen.getByText("applied VRAM 2625 MHz · 88 keys"));
    expect(await screen.findByTestId("line")).toBeTruthy();
    expect(screen.queryByText("No values are published. The xe-b70-oc plugin is off.")).toBeNull();
  });
});

describe("Curve on every GPU actuator row, and the GPU curves list", () => {
  const SNAP = {
    ...ROUTES,
    "/api/board/list": SNAP_LIST,
    "/api/board/status": SNAP_STATUS,
    "/api/board/config": { doc: { clients: SNAP_STATUS.clients }, expect: "e" },
  };

  it("every GPU actuator row offers Curve", async () => {
    serve(SNAP, []);
    render(<Gpus />);
    for (const name of ["Blackwell", "Ada", "B70"]) {
      const card = await screen.findByRole("group", { name });
      const rows = Array.from(card.querySelectorAll("[data-actuator-row]")) as HTMLElement[];
      expect(rows.length).toBeGreaterThan(0);
      for (const r of rows) expect(within(r).getByRole("button", { name: /^(View|Edit) curve$/ })).toBeTruthy();
    }
  });

  it("the GPU curves section shows the B70 power curve xe-b70-power/gt_min_mhz", async () => {
    serve(SNAP, []);
    render(<Gpus />);
    expect(await screen.findByText("GPU curves")).toBeTruthy();
    await waitFor(() => expect(screen.getAllByText("xe-b70-power/gt_min_mhz").length).toBeGreaterThan(0));
  });

  it("the overclock scalars offer Curve: xe-b70-oc/temp_limit_c opens its curve dialog", async () => {
    serve(SNAP, []);
    render(<Gpus />);
    fireEvent.click(await screen.findByText("applied VRAM 2625 MHz · 88 keys"));
    const row = (await screen.findByTitle("xe-b70-oc/temp_limit_c")).closest("[data-actuator-row]") as HTMLElement;
    fireEvent.click(within(row).getByRole("button", { name: /^(View|Edit) curve$/ }));
    expect(await screen.findByText("Curve: xe-b70-oc/temp_limit_c")).toBeTruthy();
  });

  it("the overclock voltage grid's Curve button opens the curve dialog for its own row's key", async () => {
    serve(SNAP, []);
    render(<Gpus />);
    fireEvent.click(await screen.findByText("applied VRAM 2625 MHz · 88 keys"));
    const row = (await screen.findByText("xe-b70-oc/vf0_mv")).closest('[role="row"]') as HTMLElement;
    fireEvent.click(within(row).getByRole("button", { name: "View curve" }));
    expect(await screen.findByText("Curve: xe-b70-oc/vf0_mv")).toBeTruthy();
  });

  it("the page reads the config through the hook alone, and a saved curve reloads that one read", async () => {
    const fn = serve(SNAP, []);
    render(<Gpus />);
    const b70 = await screen.findByRole("group", { name: "B70" });
    const reads = () => fn.mock.calls.filter((c) => String(c[0]) === "/api/board/config").length;
    expect(reads()).toBe(1);
    const gtRow = Array.from(b70.querySelectorAll("[data-actuator-row]")).find((r) => r.textContent?.includes("gt_min_mhz")) as HTMLElement;
    fireEvent.click(within(gtRow).getByRole("button", { name: "Edit curve" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Edit" }));
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Input" }), { target: { value: "ec/fan_cpu" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Preview" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("xe-b70-power/gt_min_mhz: curve saved.")).toBeTruthy();
    await waitFor(() => expect(reads()).toBeGreaterThan(1));
  });
});
