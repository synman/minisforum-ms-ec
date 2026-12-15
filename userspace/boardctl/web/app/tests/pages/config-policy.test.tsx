// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import Policy from "@/components/config/sections/Policy";
import { useConfigDraft, type ConfigDraft } from "@/components/config/useConfigDraft";
import { boundsOf, isManaged } from "@/lib/pages-model";
import { newCurve } from "@/lib/curve-config";
import { LIST, ROUTES, serve, type Routes } from "./fixtures";

const fixture = JSON.parse(
  readFileSync(resolve(process.cwd(), "tests/fixtures/config-fixture.json"), "utf8"),
) as { schema: Record<string, unknown> & { sections: { section: string[]; default: unknown }[] }; defaults: unknown; live: Record<string, any> };

let latest: ConfigDraft | null = null;

/** Calls useConfigDraft and renders the Policy profiles tab with the draft it returns. */
function Harness() {
  const draft = useConfigDraft();
  latest = draft;
  return <Policy draft={draft} />;
}

function now(): ConfigDraft {
  if (latest === null) throw new Error("the harness has not rendered");
  return latest;
}

/** The clients.policy value of the draft's document. */
function policyNow(): any {
  return (now().doc as { clients: { policy: unknown } }).clients.policy;
}

afterEach(() => {
  cleanup();
  latest = null;
  vi.unstubAllGlobals();
});

/** The page's routes: the stored document at sig-1, the schema, the defaults and a clean check. */
function pageRoutes(doc: unknown, list: unknown = ROUTES["/api/board/list"]): Routes {
  return {
    ...ROUTES,
    "/api/board/list": list,
    "/api/board/config": { ok: true, doc, expect: "sig-1" },
    "/api/board/config/schema": { ok: true, ...fixture.schema },
    "/api/board/config/defaults": { ok: true, doc: fixture.defaults },
    "/api/board/config/check": { ok: true, faults: [], blocking: [] },
  };
}

async function load(doc: unknown = fixture.live, list: unknown = ROUTES["/api/board/list"]) {
  serve(pageRoutes(doc, list), []);
  render(<Harness />);
  await waitFor(() => expect(now().loading).toBe(false));
  await waitFor(() => expect(now().base).toEqual(doc));
}

/** A list whose actuators are the given ones, the rest of the fixture list kept. */
function listWith(actuators: Record<string, unknown>) {
  return { ...LIST, actuators };
}

/** The field wrapper for a config path, found by its data attribute. */
function wrapperOf(path: unknown[]): HTMLElement {
  const el = document.querySelector(`[data-config-path='${JSON.stringify(path)}']`);
  if (el === null) throw new Error(`no field for ${JSON.stringify(path)}`);
  return el as HTMLElement;
}

/** Opens an MUI select by its label and picks one of its options. */
function pick(label: string, option: string) {
  fireEvent.mouseDown(screen.getByRole("combobox", { name: label }));
  fireEvent.click(within(screen.getByRole("listbox")).getByRole("option", { name: option }));
}

/** Opens the New, Copy or Rename dialog, types a name and presses Save. */
function nameAndSave(action: "New" | "Copy" | "Rename", name: string) {
  fireEvent.click(screen.getByRole("button", { name: action }));
  fireEvent.change(screen.getByRole("textbox", { name: "Profile name" }), { target: { value: name } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
}

/** The curve keys of the balanced profile, in the order their cards are drawn. */
function cardOrder(): string[] {
  return Array.from(document.querySelectorAll("[data-config-path]"))
    .map((el) => JSON.parse(el.getAttribute("data-config-path") ?? "[]") as unknown[])
    .filter((p) => p.length === 6 && p[3] === "balanced" && p[5] === "input")
    .map((p) => p[4] as string);
}

const POLICY = ["clients", "policy"];

describe("policy profiles page", () => {
  it("not configured shows the set-up button", async () => {
    const doc = structuredClone(fixture.live);
    delete doc.clients.policy;
    await load(doc);
    expect(screen.getByText("The policy is not configured, so it drives nothing.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Set up the policy" }));
    await waitFor(() => expect(now().doc).toEqual({
      ...doc,
      clients: { ...doc.clients, policy: fixture.schema.sections.find((s) => s.section[1] === "policy")?.default },
    }));
  });

  it("active profile select edits profile", async () => {
    await load();
    pick("Active profile", "quiet");
    await waitFor(() => expect(policyNow().profile).toBe("quiet"));
  });

  it("editing select does not edit the config", async () => {
    await load();
    pick("Editing", "max");
    await waitFor(() => expect(within(wrapperOf([...POLICY, "profiles", "max", "ec/pwm1", "input"])).getByDisplayValue("ec/temp_cpu")).toBeTruthy());
    expect(now().edits).toEqual([]);
  });

  it("delete is refused for the active profile", async () => {
    await load();
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(now().notice?.text).toBe("Switch to another profile before deleting the active one."));
    expect(now().edits).toEqual([]);
  });

  it("delete of a non-active profile returns the view to the active one", async () => {
    await load();
    pick("Editing", "quiet");
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(policyNow().profiles.quiet).toBeUndefined());
    expect(screen.getByRole("combobox", { name: "Editing" }).textContent).toBe("balanced");
    expect(wrapperOf([...POLICY, "profiles", "balanced", "ec/pwm2", "input"])).toBeTruthy();
  });

  it("new profile", async () => {
    await load();
    nameAndSave("New", "night");
    await waitFor(() => expect(policyNow().profiles.night).toEqual({}));
  });

  it("copy profile copies the edited profile", async () => {
    await load();
    nameAndSave("Copy", "night");
    await waitFor(() => expect(policyNow().profiles.night).toEqual(fixture.live.clients.policy.profiles.balanced));
  });

  it("rename profile renames the edited profile and follows it as active", async () => {
    await load();
    nameAndSave("Rename", "winter");
    await waitFor(() => expect(policyNow().profiles.winter).toEqual(fixture.live.clients.policy.profiles.balanced));
    expect(policyNow().profiles.balanced).toBeUndefined();
    expect(policyNow().profile).toBe("winter");
  });

  it("a refused name shows its error and keeps the dialog open", async () => {
    await load();
    nameAndSave("New", "balanced");
    expect(screen.getByText("A profile named balanced already exists.")).toBeTruthy();
    expect(screen.getByRole("textbox", { name: "Profile name" })).toBeTruthy();
    expect(policyNow().profiles.balanced).toBeTruthy();
  });

  it("editing moves to a saved profile name", async () => {
    await load();
    nameAndSave("New", "night");
    await waitFor(() => expect(screen.getByRole("combobox", { name: "Editing" }).textContent).toBe("night"));
  });

  it("a failed commit shows its error", async () => {
    const doc = structuredClone(fixture.live);
    doc.clients.policy = { dwell_s: 10, period_s: 2, profile: "", profiles: {} };
    await load(doc, listWith({ "ec/pwm4": { unit: "pwm", min: 0, max: 255, safe: 0, value: 0, floor: 0 } }));
    fireEvent.change(screen.getByRole("combobox", { name: "Add a curve" }), { target: { value: "ec/pwm4" } });
    fireEvent.click(within(screen.getByRole("listbox")).getByRole("option", { name: "ec/pwm4" }));
    await waitFor(() => expect(now().notice?.text).toBe("No such profile."));
    expect(now().edits).toEqual([]);
  });

  it("cards are drawn in key order", async () => {
    const doc = structuredClone(fixture.live);
    const balanced = doc.clients.policy.profiles.balanced;
    doc.clients.policy.profiles.balanced = Object.fromEntries(Object.entries(balanced).reverse());
    await load(doc);
    expect(cardOrder()).toEqual(Object.keys(balanced).sort());
  });

  it("Add a curve offers only keys the profile lacks", async () => {
    await load(fixture.live, listWith({
      "ec/pwm1": { unit: "pwm", min: 0, max: 200, safe: 0, value: 0, floor: 0 },
      "ec/pwm4": { unit: "pwm", min: 0, max: 255, safe: 0, value: 0, floor: 0 },
    }));
    fireEvent.change(screen.getByRole("combobox", { name: "Add a curve" }), { target: { value: "ec/" } });
    const options = screen.getAllByRole("option").map((o) => o.textContent);
    expect(options).toContain("ec/pwm4");
    expect(options).not.toContain("ec/pwm1");
  });

  it("add a curve writes the bounded two-point curve", async () => {
    const list = listWith({ "ec/pwm4": { unit: "pwm", min: 0, max: 255, safe: 0, value: 0, floor: 0 } });
    await load(fixture.live, list);
    fireEvent.change(screen.getByRole("combobox", { name: "Add a curve" }), { target: { value: "ec/pwm4" } });
    fireEvent.click(within(screen.getByRole("listbox")).getByRole("option", { name: "ec/pwm4" }));
    const bounds = boundsOf(list, "ec/pwm4");
    if (bounds === null) throw new Error("ec/pwm4 has no bounds");
    await waitFor(() => expect(policyNow().profiles.balanced["ec/pwm4"]).toEqual(newCurve(bounds)));
  });

  it("a key with no bounds gets the two-point literal and the points table", async () => {
    await load(fixture.live, listWith({ "zz/nobounds": { unit: "pwm", value: 0 } }));
    fireEvent.change(screen.getByRole("combobox", { name: "Add a curve" }), { target: { value: "zz/nobounds" } });
    fireEvent.click(within(screen.getByRole("listbox")).getByRole("option", { name: "zz/nobounds" }));
    await waitFor(() => expect(policyNow().profiles.balanced["zz/nobounds"]).toEqual({
      input: "",
      points: [[40, 0], [80, 100]],
    }));
    expect(within(wrapperOf([...POLICY, "profiles", "balanced", "zz/nobounds", "points"])).getAllByRole("button", { name: "Move down" }).length).toBeGreaterThan(0);
  });

  it("a key with bounds draws the curve editor, not the points table", async () => {
    await load();
    const wrap = wrapperOf([...POLICY, "profiles", "balanced", "ec/pwm1", "points"]);
    expect(within(wrap).getByRole("slider", { name: "point 0" })).toBeTruthy();
    expect(within(wrap).queryByRole("button", { name: "Move down" })).toBeNull();
  });

  it("the curve editor writes the points it moves", async () => {
    await load();
    fireEvent.keyDown(screen.getByRole("slider", { name: "point 0" }), { key: "ArrowUp" });
    await waitFor(() => expect(policyNow().profiles.balanced["ec/pwm1"].points[0]).not.toEqual([45, 77]));
    expect(policyNow().profiles.balanced["ec/pwm1"].points[1]).toEqual([60, 128]);
  });

  it("the curve editor draws the actuator unit", async () => {
    await load();
    const text = wrapperOf([...POLICY, "profiles", "balanced", "ec/pwm1", "points"]).textContent ?? "";
    expect(text).toContain("pwm");
    expect(text).not.toContain("°C");
  });

  it("new curve shows the input fault", async () => {
    await load(fixture.live, listWith({ "ec/pwm4": { unit: "pwm", min: 0, max: 255, safe: 0, value: 0, floor: 0 } }));
    fireEvent.change(screen.getByRole("combobox", { name: "Add a curve" }), { target: { value: "ec/pwm4" } });
    fireEvent.click(within(screen.getByRole("listbox")).getByRole("option", { name: "ec/pwm4" }));
    await waitFor(() => expect(screen.getAllByText(/must be a key like plugin\/name/).length).toBeGreaterThan(0));
  });

  it("remove curve", async () => {
    await load();
    fireEvent.click(screen.getAllByRole("button", { name: "Remove curve" })[0]);
    await waitFor(() => expect(policyNow().profiles.balanced["ec/pwm1"]).toBeUndefined());
  });

  it("curve on an unmanaged key shows the caption", async () => {
    const doc = structuredClone(fixture.live);
    doc.clients.policy.profiles.balanced["zz/unmanaged"] = { input: "ec/temp_cpu", points: [[40, 0], [80, 100]] };
    expect(isManaged(doc, "zz/unmanaged")).toBe(false);
    await load(doc);
    expect(screen.getByText("Not managed, so this curve drives nothing.")).toBeTruthy();
  });

  it("curve fields carry their path", async () => {
    await load();
    expect(document.querySelector(`[data-config-path='${JSON.stringify([...POLICY, "profiles", "balanced", "ec/pwm1", "input"])}']`)).not.toBeNull();
  });

  it("every policy path has a control", async () => {
    await load();
    for (const path of [[...POLICY, "period_s"], [...POLICY, "dwell_s"], [...POLICY, "profile"], [...POLICY, "profiles"]]) {
      expect(wrapperOf(path)).toBeTruthy();
    }
  });
});
