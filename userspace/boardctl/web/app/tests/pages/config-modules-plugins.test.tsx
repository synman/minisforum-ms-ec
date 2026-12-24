// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { docNow, fixture, liveWith, load, wrapperPaths } from "./modules-harness";

describe("config modules tab", () => {
  it("plugin switch edits enabled", async () => {
    const { container } = await load();
    const wrapper = container.querySelector(`[data-config-path='${JSON.stringify(["plugins", "ec", "enabled"])}']`) as HTMLElement;
    const before = docNow().plugins.ec.enabled === true;
    fireEvent.click(within(wrapper).getByRole("switch", { hidden: true }));
    expect(docNow().plugins.ec.enabled).toBe(!before);
  });

  it("plugin with a schema shows its fields", async () => {
    const { container } = await load();
    expect(wrapperPaths(container)).toContainEqual(["plugins", "lanes", "lanes"]);
  });

  it("plugin extra keys go to Other fields", async () => {
    await load(liveWith((doc) => { doc.plugins.ec.foo = 1; }));
    const box = screen.getByLabelText("Other fields") as HTMLTextAreaElement;
    expect(box.value).toContain('"foo": 1');
  });

  it("plugin settings caption shown", async () => {
    await load();
    expect(screen.getByText("A switch here is saved with your other changes. The Plugins page switches at once.")).toBeTruthy();
  });

  it("other fields keeps the described keys", async () => {
    await load(liveWith((doc) => { doc.plugins.ec.enabled = true; doc.plugins.ec.foo = 1; }));
    const box = screen.getByLabelText("Other fields") as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: '{"enabled": false, "foo": 2}' } });
    expect(docNow().plugins.ec.enabled).toBe(true);
    expect(docNow().plugins.ec.foo).toBe(2);
  });

  it("other fields does not override a schema field", async () => {
    const original = fixture.live.plugins.lanes.lanes;
    await load(liveWith((doc) => { doc.plugins.lanes.extra = 1; }));
    const box = screen.getByLabelText("Other fields") as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: JSON.stringify({ lanes: {}, extra: 2 }) } });
    expect(docNow().plugins.lanes.lanes).toEqual(original);
    expect(docNow().plugins.lanes.extra).toBe(2);
  });

  it("other fields reports bad JSON", async () => {
    await load(liveWith((doc) => { doc.plugins.ec.foo = 1; }));
    const box = screen.getByLabelText("Other fields") as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: "{" } });
    expect(screen.getByText("Not valid JSON.")).toBeTruthy();
    expect(docNow().plugins.ec.foo).toBe(1);
  });

  it("plugin summary shows its state", async () => {
    await load();
    const summary = screen.getByText("xe").closest(".MuiAccordionSummary-root") as HTMLElement;
    expect(within(summary).getByText("running")).toBeTruthy();
    const ec = screen.getByText("ec").closest(".MuiAccordionSummary-root") as HTMLElement;
    expect(within(ec).getByText("off")).toBeTruthy();
  });
});
