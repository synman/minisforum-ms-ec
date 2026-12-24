// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { ownerTab } from "@/lib/config-sections";
import { leafPaths, type Path } from "@/lib/config-schema";
import { docNow, fixture, liveWith, load, now, wrapperPaths } from "./modules-harness";

describe("config modules tab", () => {
  it("alerts absent shows set up", async () => {
    await load(liveWith((doc) => delete doc.clients.alerts));
    expect(screen.getByText("Alerts are not configured, so nothing is sent.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Set up alerts" }));
    expect(docNow()).toMatchObject({ clients: { alerts: { account_id: "", group_id: "", session: "" } } });
    const paths = now().faults.map((f) => JSON.stringify(f.path));
    expect(paths).toContain(JSON.stringify(["clients", "alerts", "account_id"]));
    expect(paths).toContain(JSON.stringify(["clients", "alerts", "group_id"]));
    expect(paths).toContain(JSON.stringify(["clients", "alerts", "session"]));
  });

  it("alerts remove", async () => {
    await load();
    fireEvent.click(screen.getByRole("button", { name: "Remove alerts" }));
    expect(docNow().clients.alerts).toBeUndefined();
  });

  it("alerts bearer caption shown", async () => {
    await load();
    expect(screen.getByText("The Signal bearer stays in the vault and is never shown here.")).toBeTruthy();
  });

  it("drift add and remove a check", async () => {
    await load();
    const before = docNow().clients.drift.checks.length;
    fireEvent.click(screen.getByRole("button", { name: "Add a check" }));
    const checks = docNow().clients.drift.checks;
    expect(checks).toHaveLength(before + 1);
    expect(checks[before]).toEqual({ name: "", path: "", regex: "", expect: "", plugins: [] });
    fireEvent.click(screen.getAllByRole("button", { name: "Remove check" })[0]);
    expect(docNow().clients.drift.checks).toHaveLength(before);
  });

  it("drift absent shows set up", async () => {
    await load(liveWith((doc) => delete doc.clients.drift));
    expect(screen.getByText("No drift checks are configured.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Set up drift checks" }));
    const sectionDefault = fixture.schema.sections.find((s) => s.section[0] === "clients" && s.section[1] === "drift")?.default;
    expect(docNow().clients.drift).toEqual(sectionDefault);
  });

  it("display edits hide_fans and fan_rpm", async () => {
    const { container } = await load();
    const hide = container.querySelector(`[data-config-path='${JSON.stringify(["clients", "ui", "hide_fans"])}'] input`) as HTMLInputElement;
    fireEvent.change(hide, { target: { value: "ec/pwm1" } });
    fireEvent.keyDown(hide, { key: "Enter" });
    expect(docNow().clients.ui.hide_fans).toContain("ec/pwm1");
    expect(container.querySelector(`[data-config-path='${JSON.stringify(["clients", "ui", "fan_rpm"])}']`)).toBeTruthy();
  });

  it("terminal dashboard group lists thirteen settings", async () => {
    const { container } = await load();
    const tui = wrapperPaths(container).filter(
      (p) => p.length === 3 && p[0] === "clients" && p[1] === "ui" && String(p[2]).startsWith("tui_"),
    );
    expect(tui).toHaveLength(13);
  });

  it("unknown client section gets a JSON box", async () => {
    await load(liveWith((doc) => { doc.clients.mystery = { a: 1 }; }));
    expect(screen.getByText("No schema is installed for this section.")).toBeTruthy();
    expect(screen.getByLabelText("mystery")).toBeTruthy();
  });

  it("no Other sections panel when none", async () => {
    await load();
    expect(screen.queryByText("Other sections")).toBeNull();
    expect(screen.queryByText("No schema is installed for this section.")).toBeNull();
  });

  it("every module path has a control", async () => {
    const { container } = await load();
    const wrappers = wrapperPaths(container);
    const leaves = leafPaths(now().schema!).filter((p) => ownerTab(p) === "modules");
    const statusPlugins = Object.keys((now().status as { plugins?: object }).plugins ?? {});
    const docPlugins = Object.keys(docNow().plugins ?? {});
    const switches: Path[] = [...new Set([...statusPlugins, ...docPlugins])].map((name) => ["plugins", name, "enabled"]);
    const required = [...leaves, ...switches];
    expect(leaves.length).toBeGreaterThan(0);
    for (const path of required) {
      // Exact match: a section-level wrapper must not stand in for one control.
      const has = wrappers.some((w) => w.length === path.length && w.every((seg, i) => seg === path[i]));
      expect(has, JSON.stringify(path)).toBe(true);
    }
  });

  it("drift check card shows all five fields", async () => {
    const { container } = await load();
    for (const key of ["name", "path", "regex", "expect", "plugins"]) {
      expect(wrapperPaths(container)).toContainEqual(["clients", "drift", "checks", 0, key]);
    }
  });

  it("terminal dashboard caption shown", async () => {
    await load();
    expect(
      screen.getByText("These settings change the terminal dashboard only. A setting left at default uses the dashboard's built-in value."),
    ).toBeTruthy();
  });
});
