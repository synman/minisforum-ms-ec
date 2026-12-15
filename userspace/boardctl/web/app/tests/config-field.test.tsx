// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { useState, type ReactNode } from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import Field, { type FieldHost } from "@/components/config/Field";
import GenericSection from "@/components/config/GenericSection";
import { removeAt, setAt, type Fault, type Path, type SchemaNode, type SchemaReply } from "@/lib/config-schema";

afterEach(() => cleanup());

const fixture = JSON.parse(
  readFileSync(resolve(process.cwd(), "tests/fixtures/config-fixture.json"), "utf8"),
) as { schema: SchemaReply; defaults: Record<string, unknown>; live: Record<string, unknown> };
const schema = fixture.schema;
const SUGGESTIONS = { actuators: [], readings: ["ec/temp_cpu"], plugins: [] };

type Call = { op: "set" | "remove" | "reset"; path: Path; value?: unknown };

function coreNode(key: string): SchemaNode {
  return (schema.core.fields as Record<string, SchemaNode>)[key];
}

function sectionField(seg0: string, seg1: string, field: string): SchemaNode {
  const section = schema.sections.find((s) => s.section[0] === seg0 && s.section[1] === seg1);
  return (section?.schema.fields as Record<string, SchemaNode>)[field];
}

/** A stateful fake host: writes update the document and re-render, and every call is recorded. */
function Harness({ initial, calls, faults = [], children }: {
  initial: unknown; calls: Call[]; faults?: Fault[]; children: (host: FieldHost) => ReactNode;
}) {
  const [doc, setDoc] = useState<unknown>(initial);
  const host: FieldHost = {
    schema,
    defaultsDoc: fixture.defaults,
    doc,
    faults,
    suggestions: SUGGESTIONS,
    set: (p, v) => {
      calls.push({ op: "set", path: p, value: v });
      setDoc((d: unknown) => setAt(d, p, v));
    },
    remove: (p) => {
      calls.push({ op: "remove", path: p });
      setDoc((d: unknown) => removeAt(d, p));
    },
    reset: (p) => {
      calls.push({ op: "reset", path: p });
      setDoc((d: unknown) => removeAt(d, p));
    },
  };
  return <>{children(host)}</>;
}

function mount(node: SchemaNode, path: Path, initial: unknown, faults: Fault[] = []) {
  const calls: Call[] = [];
  const view = render(
    <Harness initial={initial} calls={calls} faults={faults}>
      {(host) => <Field host={host} path={path} node={node} />}
    </Harness>,
  );
  return { calls, ...view };
}

describe("Field controls (§8.2)", () => {
  it("C1 number", () => {
    const { calls } = mount(coreNode("tick_s"), ["tick_s"], {});
    const input = screen.getByLabelText("Tick");
    fireEvent.change(input, { target: { value: "2.5" } });
    expect(calls).toContainEqual({ op: "set", path: ["tick_s"], value: 2.5 });
    expect(screen.getByText("at least 0.01 s")).toBeTruthy();
    const before = calls.length;
    fireEvent.change(input, { target: { value: "abc" } });
    expect(calls.length).toBe(before);
    expect(screen.getByText("Enter a number.")).toBeTruthy();
  });

  it("C2 integer", () => {
    const { calls } = mount(coreNode("trip_clear_ticks"), ["trip_clear_ticks"], {});
    fireEvent.change(screen.getByLabelText("Ticks below before a trip clears"), { target: { value: "1.5" } });
    expect(calls).toEqual([]);
    expect(screen.getByText("Enter a whole number.")).toBeTruthy();
  });

  it("C3 string with suggestions", () => {
    const curveInput: SchemaNode = { type: "string", format: "key", suggest: "readings", label: "Input reading" };
    const { calls } = mount(curveInput, ["clients", "policy", "profiles", "balanced", "ec/pwm1", "input"], {
      clients: { policy: { profiles: { balanced: { "ec/pwm1": { input: "" } } } } },
    });
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "ec" } });
    expect(screen.getByRole("option", { name: "ec/temp_cpu" })).toBeTruthy();
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "x/y" } });
    expect(calls).toContainEqual({
      op: "set",
      path: ["clients", "policy", "profiles", "balanced", "ec/pwm1", "input"],
      value: "x/y",
    });
  });

  it("C4 boolean", () => {
    const node = schema.plugin_entry.fields as Record<string, SchemaNode>;
    const { calls } = mount(node.enabled, ["plugins", "ec", "enabled"], { plugins: { ec: {} } });
    fireEvent.click(screen.getByRole("switch", { name: "On" }));
    expect(calls).toContainEqual({ op: "set", path: ["plugins", "ec", "enabled"], value: true });
  });

  it("C5 null_ok", () => {
    const node = fixture.schema.core.fields as Record<string, SchemaNode>;
    const splitW = node.split_w;
    const path = ["split_w"];
    const { calls } = mount(splitW, path, {
      split_w: { "nvml-gpu/ada_power_limit_w": 80, "nvml-gpu/blackwell_power_limit_w": 90 },
    });
    const inner = ["split_w", "nvml-gpu/ada_power_limit_w"];
    expect(document.querySelector(`[data-config-path='${JSON.stringify(inner)}']`)).not.toBeNull();
    fireEvent.click(screen.getByRole("checkbox", { name: "Read the shares from the rtx-power files" }));
    expect(calls).toContainEqual({ op: "set", path, value: null });
    expect(document.querySelector(`[data-config-path='${JSON.stringify(inner)}']`)).toBeNull();
  });

  it("C6 list of strings", () => {
    const node = sectionField("clients", "ui", "hide_fans");
    const { calls } = mount(node, ["clients", "ui", "hide_fans"], { clients: { ui: {} } });
    const input = screen.getByRole("combobox");
    fireEvent.change(input, { target: { value: "ec/pwm4" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(calls).toContainEqual({ op: "set", path: ["clients", "ui", "hide_fans"], value: ["ec/pwm4"] });
  });

  it("C7 list of objects", () => {
    const node = sectionField("clients", "drift", "checks");
    const path = ["clients", "drift", "checks"];
    const first = { name: "fw", path: "/sys/version", expect: "1.2" };
    const { calls } = mount(node, path, { clients: { drift: { checks: [first] } } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    expect((calls.at(-1)?.value as unknown[]).length).toBe(2);
    fireEvent.click(screen.getAllByRole("button", { name: "Remove" })[1]);
    expect(calls.at(-1)).toEqual({ op: "set", path, value: [first] });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    fireEvent.click(screen.getAllByRole("button", { name: "Move down" })[0]);
    const swapped = calls.at(-1)?.value as unknown[];
    expect(swapped).toHaveLength(2);
    expect(swapped[1]).toEqual(first);
  });

  it("C8 map", () => {
    const node = coreNode("trips");
    const { calls } = mount(node, ["trips"], { trips: {} });
    fireEvent.change(screen.getByLabelText("New name", { selector: "input" }), { target: { value: "ec/temp_cpu" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    expect(calls).toContainEqual({ op: "set", path: ["trips"], value: { "ec/temp_cpu": 0 } });
    const before = calls.length;
    fireEvent.change(screen.getByLabelText("New name", { selector: "input" }), { target: { value: "ec/temp_cpu" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    expect(calls.length).toBe(before);
    expect(screen.getByText("That name is already used.")).toBeTruthy();
  });

  it("C9 object", () => {
    const node: SchemaNode = {
      type: "object", extra: "keep", fields: { enabled: { type: "boolean", label: "On" } },
    };
    const path = ["plugins", "ec"];
    const { calls } = mount(node, path, { plugins: { ec: { enabled: true, foo: 1 } } });
    expect(screen.getByLabelText("Other fields")).toHaveProperty("value", '{\n  "foo": 1\n}');
    fireEvent.change(screen.getByLabelText("Other fields"), { target: { value: '{"foo": 2}' } });
    expect(calls).toContainEqual({ op: "set", path, value: { enabled: true, foo: 2 } });
  });

  it("C10 tuple", () => {
    const node: SchemaNode = {
      type: "tuple", items: [{ type: "number", finite: true }, { type: "integer" }],
    };
    const { calls } = mount(node, ["p"], { p: [45, 77] });
    const boxes = screen.getAllByRole("textbox");
    fireEvent.change(boxes[1], { target: { value: "80" } });
    expect(calls).toContainEqual({ op: "set", path: ["p"], value: [45, 80] });
  });

  it("C11 any_of", () => {
    const lanes = sectionField("plugins", "lanes", "lanes") as SchemaNode;
    const laneNode = lanes.values as SchemaNode;
    const path = ["plugins", "lanes", "lanes", "x"];
    const { calls } = mount(laneNode, path, { plugins: { lanes: { lanes: { x: 8080 } } } });
    const form = screen.getByRole("combobox", { name: "Form" });
    expect(form.textContent).toContain("Port on this host");
    fireEvent.mouseDown(form);
    fireEvent.click(screen.getAllByRole("option")[1]);
    expect(calls).toContainEqual({ op: "set", path, value: { host: "", port: 0 } });
  });

  it("C12 json", () => {
    const { calls } = mount({ type: "json" }, ["clients", "mystery"], {});
    const box = screen.getByLabelText("mystery");
    fireEvent.change(box, { target: { value: '{"a": 1}' } });
    expect(calls).toContainEqual({ op: "set", path: ["clients", "mystery"], value: { a: 1 } });
    const before = calls.length;
    fireEvent.change(box, { target: { value: "{" } });
    expect(calls.length).toBe(before);
    expect(screen.getByText("Not valid JSON.")).toBeTruthy();
  });

  it("default mark and reset", () => {
    const { calls } = mount(coreNode("tick_s"), ["tick_s"], {});
    expect(screen.getByText("default")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Tick"), { target: { value: "2" } });
    fireEvent.click(screen.getByRole("button", { name: "Reset Tick to default" }));
    expect(calls.at(-1)).toEqual({ op: "reset", path: ["tick_s"] });
  });

  it("fault text shows under its field", () => {
    const message = "tick_s: must be at least 0.01";
    mount(coreNode("tick_s"), ["tick_s"], {}, [{ path: ["tick_s"], code: "min", message }]);
    expect(screen.getByText(message).closest("[data-config-path]")?.getAttribute("data-config-path")).toBe('["tick_s"]');
  });

  it("wrapper carries the path", () => {
    mount(coreNode("tick_s"), ["tick_s"], {});
    expect(document.querySelector("[data-config-path='[\"tick_s\"]']")).not.toBeNull();
  });
});

describe("device caption and whole-number check (§8.2 C2, kind)", () => {
  it("a device key shows the board caption", () => {
    mount(coreNode("trip_clear_ticks"), ["trip_clear_ticks"], {});
    expect(screen.getByText("Reaches the board.")).toBeTruthy();
  });

  it("a daemon key shows no board caption", () => {
    mount(coreNode("tick_s"), ["tick_s"], {});
    expect(screen.queryByText("Reaches the board.")).toBeNull();
  });

  it("C2 integer refuses 2.0 with the whole-number message and no call", () => {
    const { calls } = mount(coreNode("trip_clear_ticks"), ["trip_clear_ticks"], {});
    fireEvent.change(screen.getByLabelText("Ticks below before a trip clears"), { target: { value: "2.0" } });
    expect(calls).toEqual([]);
    expect(screen.getByText("Enter a whole number.")).toBeTruthy();
  });
});

describe("map key cell (§8.2 C8)", () => {
  it("typing keeps the same row and focus; the name commits on blur", () => {
    const { calls } = mount(coreNode("trips"), ["trips"], { trips: { "ec/temp_cpu": 0 } });
    const key = screen.getByDisplayValue("ec/temp_cpu") as HTMLInputElement;
    fireEvent.change(key, { target: { value: "ec/pwm9" } });
    expect(screen.getByDisplayValue("ec/pwm9")).toBe(key);
    expect(calls).toEqual([]);
    fireEvent.blur(key);
    expect(calls).toContainEqual({ op: "set", path: ["trips"], value: { "ec/pwm9": 0 } });
  });

  it("an empty name keeps the old name and makes no call", () => {
    const { calls } = mount(coreNode("trips"), ["trips"], { trips: { "ec/temp_cpu": 0 } });
    const key = screen.getByDisplayValue("ec/temp_cpu") as HTMLInputElement;
    fireEvent.change(key, { target: { value: "" } });
    fireEvent.blur(key);
    expect(calls).toEqual([]);
    expect(key.value).toBe("ec/temp_cpu");
  });

  it("a used name keeps the old name and shows the clash", () => {
    const { calls } = mount(coreNode("trips"), ["trips"], { trips: { a: 0, b: 0 } });
    const first = screen.getAllByLabelText("Name")[0] as HTMLInputElement;
    fireEvent.change(first, { target: { value: "b" } });
    fireEvent.blur(first);
    expect(calls).toEqual([]);
    expect(first.value).toBe("a");
    expect(screen.getByText("That name is already used.")).toBeTruthy();
  });
});

describe("generic section (§4.1)", () => {
  const uiSection = fixture.schema.sections.find((s) => s.section[0] === "clients" && s.section[1] === "ui");

  it("generic section offers Add when absent", () => {
    const calls: Call[] = [];
    render(
      <Harness initial={{}} calls={calls}>
        {(host) => <GenericSection host={host} path={["clients", "ui"]} title="Display" />}
      </Harness>,
    );
    expect(screen.getByText("Not configured")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Add this section" }));
    expect(calls).toContainEqual({ op: "set", path: ["clients", "ui"], value: uiSection?.default ?? {} });
  });

  it("generic section draws the field when present", () => {
    const calls: Call[] = [];
    render(
      <Harness initial={{ clients: { ui: { hide_fans: ["ec/pwm1"] } } }} calls={calls}>
        {(host) => <GenericSection host={host} path={["clients", "ui"]} title="Display" />}
      </Harness>,
    );
    expect(screen.queryByText("Not configured")).toBeNull();
    expect(screen.getByText("Display")).toBeTruthy();
    expect(document.querySelector(`[data-config-path='${JSON.stringify(["clients", "ui", "hide_fans"])}']`)).not.toBeNull();
    expect(calls).toEqual([]);
  });
});
