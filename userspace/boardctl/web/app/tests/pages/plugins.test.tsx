// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import Plugins from "@/components/views/Plugins";
import { pluginBody } from "@/lib/pages-model";
import { COLOR } from "@/lib/tokens";
import { ROUTES, STATUS, serve } from "./fixtures";
import { SNAP_LIST, SNAP_STATUS } from "../fixtures/snap";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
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

describe("page table: one test per row", () => {
  it("page 5 Plugins: each row shows name, state, keys, error or —, and its switch", async () => {
    serve({ ...ROUTES, "/api/board/status": { ...STATUS, plugins: { ec: { state: "off", error: "boom" }, xe: { state: "running", error: null } } } }, []);
    render(<Plugins />);
    expect(await screen.findByText("boom")).toBeTruthy();
    expect(screen.getByLabelText("ec/pwm1")).toBeTruthy();
    expect(screen.getByText("off")).toBeTruthy();
    expect(screen.getByRole("columnheader", { name: "Switch" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Turn on" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Turn off" })).toBeTruthy();
    expect(screen.getAllByText("—").length).toBeGreaterThan(0);
  });
});

describe("Other controls: the plugins' own actuators, with Set, Clear and Curve", () => {
  it("lists thermal, igpu and amt keys with Set, Clear and Curve, and no key another page owns", async () => {
    const actuator = { unit: "", min: 0, max: 100, safe: 0, value: 1, floor: 0 };
    const list = {
      readings: {},
      actuators: Object.fromEntries(
        ["thermal/fan_a", "igpu/gt_max", "amt/power", "ec/pwm1", "cpu-freq/policy0_epp", "ecoflow/xboost"].map((k) => [k, actuator]),
      ),
    };
    serve({ ...ROUTES, "/api/board/list": list }, []);
    render(<Plugins />);
    for (const key of ["thermal/fan_a", "igpu/gt_max", "amt/power"]) {
      const row = (await screen.findByTitle(key)).closest("tr") as HTMLElement;
      for (const name of ["Set", "Clear", /^(View|Edit) curve$/]) expect(within(row).getByRole("button", { name })).toBeTruthy();
    }
    expect(screen.queryByTitle("cpu-freq/policy0_epp")).toBeNull();
    expect(screen.queryByTitle("ecoflow/xboost")).toBeNull();
    // ec/ keys are owned by fans (ownerOf), so no ec/ actuator row appears here. The plugin table's chips carry no td.
    expect(document.querySelectorAll('td[title^="ec/"]')).toHaveLength(0);
  });

  it("Other curves lists the plugins' thermal and igpu curves and no fans curve", async () => {
    const config = {
      doc: { clients: { policy: { profile: "quiet", profiles: { quiet: {
        "thermal/fan_a": { input: "thermal/temp", points: [[30, 0], [60, 100]] },
        "igpu/gt_max": { input: "igpu/temp", points: [[30, 0], [60, 100]] },
        "ec/pwm1": { input: "ec/temp_board2", points: [[30, 0], [60, 121]] },
      } } } } },
      expect: "sig-1",
    };
    serve({ ...ROUTES, "/api/board/config": config }, []);
    render(<Plugins />);
    expect(await screen.findByText("thermal/fan_a", { selector: "p" })).toBeTruthy();
    expect(screen.getByText("igpu/gt_max", { selector: "p" })).toBeTruthy();
    expect(screen.queryByText("ec/pwm1", { selector: "p" })).toBeNull();
  });

  it("a switch result shows one notice, in the error colour", async () => {
    serve(ROUTES, [], { ok: false, error: "refused" });
    render(<Plugins />);
    fireEvent.click(await screen.findByRole("button", { name: "Turn on" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("ec: not sent, refused")).toBeTruthy();
    expect(document.querySelectorAll('[role="alert"]')).toHaveLength(1);
    expect(document.querySelector(".MuiAlert-colorError")).not.toBeNull();
  });

  it("the Other curves section renders, and the plugin switches still render", async () => {
    serve(ROUTES, []);
    render(<Plugins />);
    expect(await screen.findByText("Other curves")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Turn on" })).toBeTruthy();
  });
});

// jsdom drops a var() inside a gradient, so the card bar's background is read from the emitted rule for its class.
const emittedRule = (el: HTMLElement) => {
  const cls = [...el.classList].find((c) => c.startsWith("css-"));
  const css = Array.from(document.querySelectorAll("style")).map((s) => s.textContent ?? "").join("\n");
  return css.split("}").filter((r) => cls !== undefined && r.includes(`.${cls}`)).join("}");
};

describe("Plugins on the live snapshot", () => {
  it("counts Running, Off and Faulted and shows cpu-freq as six chips and +118 more", async () => {
    // The subset fixture holds two cpu-freq keys. The live list has 124; this builds the same 124 names (two from the subset, 122 added).
    const cpuFreq = Object.fromEntries(Array.from({ length: 122 }, (_, i) => [`cpu-freq/policy${i}_min_mhz`, {}]));
    const list = { ...SNAP_LIST, actuators: { ...SNAP_LIST.actuators, ...cpuFreq } };
    serve({ "/api/board/status": SNAP_STATUS, "/api/board/list": list }, []);
    render(<Plugins />);
    const count = async (label: string) => within(await screen.findByRole("group", { name: label })).getByTestId("stat-value").textContent;
    expect(await count("Running")).toBe("17");
    expect(await count("Off")).toBe("4");
    expect(await count("Faulted")).toBe("0");
    expect(within(screen.getByRole("group", { name: "Running" })).getByText("of 21 plugins")).toBeTruthy();
    expect(within(screen.getByRole("group", { name: "Off" })).getByText("switched off or skipped")).toBeTruthy();
    expect(within(screen.getByRole("group", { name: "Faulted" })).getByText("none")).toBeTruthy();
    expect(emittedRule(screen.getByRole("group", { name: "Running" }).firstElementChild as HTMLElement)).toContain(COLOR.green);

    const row = screen.getByText("cpu-freq").closest("tr");
    expect(row).not.toBeNull();
    // The state pill is a chip too, so the key chips are counted by their full-key aria-label.
    expect(row?.querySelectorAll('[aria-label^="cpu-freq/"]')).toHaveLength(6);
    const more = within(row as HTMLElement).getByRole("button", { name: "+118 more" });
    fireEvent.click(more);
    expect(row?.querySelectorAll('[aria-label^="cpu-freq/"]')).toHaveLength(124);
    expect(within(row as HTMLElement).getByRole("button", { name: "show fewer" })).toBeTruthy();
    expect(screen.getByLabelText("cpu-freq/policy23_min_mhz")).toBeTruthy();
    fireEvent.click(within(row as HTMLElement).getByRole("button", { name: "show fewer" }));
    expect(within(row as HTMLElement).getByRole("button", { name: "+118 more" })).toBeTruthy();
    await waitFor(() => expect(row?.querySelectorAll('[aria-label^="cpu-freq/"]')).toHaveLength(6));
  });

  it("shows the ec row's four PWM keys as chips named by their full key", async () => {
    serve({ "/api/board/status": SNAP_STATUS, "/api/board/list": SNAP_LIST }, []);
    render(<Plugins />);
    for (const k of ["ec/pwm1", "ec/pwm2", "ec/pwm3", "ec/pwm4"]) expect(await screen.findByLabelText(k)).toBeTruthy();
  });

  it("a faulted plugin shows a red pill and its error", async () => {
    serve({ ...ROUTES, "/api/board/status": { ...STATUS, plugins: { ec: { state: "faulted", error: "boom" } } } }, []);
    render(<Plugins />);
    const pill = await screen.findByText("faulted");
    expect(pill.closest(".MuiChip-colorError")).not.toBeNull();
    expect(screen.getByText("boom")).toBeTruthy();
    expect(screen.getByText("boom").style.color).toBe(COLOR.red);
  });

  it("a faulted row gets the red edge, and the Faulted card's bar is red", async () => {
    serve({ ...ROUTES, "/api/board/status": { ...STATUS, plugins: { ec: { state: "faulted", error: "boom" } } } }, []);
    render(<Plugins />);
    const td = (await screen.findByText("ec", { selector: "td" })).closest("td") as HTMLElement;
    expect(getComputedStyle(td).boxShadow).toContain(COLOR.red);
    const card = screen.getByRole("group", { name: "Faulted" });
    expect(emittedRule(card.firstElementChild as HTMLElement)).toContain(COLOR.red);
    expect(within(card).getByText("need attention")).toBeTruthy();
  });

  it("a healthy card bar is slate, and the switches are coloured by what they do", async () => {
    serve({ ...ROUTES, "/api/board/status": { ...STATUS, plugins: { ec: { state: "off", error: null }, xe: { state: "running", error: null } } } }, []);
    render(<Plugins />);
    const card = await screen.findByRole("group", { name: "Faulted" });
    expect(emittedRule(card.firstElementChild as HTMLElement)).toContain(COLOR.slate);
    expect(within(card).getByText("none")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Turn on" }).classList.contains("MuiButton-colorSuccess")).toBe(true);
    expect(screen.getByRole("button", { name: "Turn off" }).classList.contains("MuiButton-colorInherit")).toBe(true);
  });
});
