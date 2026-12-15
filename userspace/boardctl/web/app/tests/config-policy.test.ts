import { describe, expect, it } from "vitest";
import {
  addProfile, copyProfile, deleteProfile, removeCurve, renameProfile, setCurve, switchProfile,
} from "@/lib/config-policy";

const C = { input: "ec/temp_cpu", points: [[40, 0], [80, 100]] };

type Table = Record<string, { input: string; points: number[][] }>;

function base() {
  return { profile: "a", profiles: { a: { "ec/pwm1": structuredClone(C) }, b: {} } };
}

describe("config-policy", () => {
  it("PP1 switchProfile", () => {
    expect(switchProfile(base(), "b")).toEqual({ value: { profile: "b", profiles: base().profiles } });
    expect(switchProfile(base(), "zz")).toEqual({ error: "No such profile." });
  });

  it("PP2 addProfile", () => {
    const r = addProfile(base(), "c");
    expect(r).toEqual({ value: { profile: "a", profiles: { ...base().profiles, c: {} } } });
    expect(addProfile(base(), "")).toEqual({ error: "Name the profile." });
    expect(addProfile(base(), "a")).toEqual({ error: "A profile named a already exists." });
  });

  it("PP3 copyProfile", () => {
    const r = copyProfile(base(), "a", "c");
    expect(r).toEqual({ value: { profile: "a", profiles: { ...base().profiles, c: { "ec/pwm1": C } } } });
    expect(copyProfile(base(), "a", "")).toEqual({ error: "Name the profile." });
    expect(copyProfile(base(), "a", "b")).toEqual({ error: "A profile named b already exists." });
    expect(copyProfile(base(), "zz", "c")).toEqual({ error: "No such profile." });
  });

  it("PP4 renameProfile", () => {
    const r = renameProfile(base(), "a", "x");
    expect(r).toEqual({ value: { profile: "x", profiles: { x: { "ec/pwm1": C }, b: {} } } });
    expect(renameProfile(base(), "a", "")).toEqual({ error: "Name the profile." });
    expect(renameProfile(base(), "a", "b")).toEqual({ error: "A profile named b already exists." });
    expect(renameProfile(base(), "zz", "x")).toEqual({ error: "No such profile." });
  });

  it("PP5 deleteProfile", () => {
    expect(deleteProfile(base(), "b")).toEqual({ value: { profile: "a", profiles: { a: { "ec/pwm1": C } } } });
    expect(deleteProfile(base(), "a")).toEqual({ error: "Switch to another profile before deleting the active one." });
    expect(deleteProfile(base(), "zz")).toEqual({ error: "No such profile." });
  });

  it("PP6 setCurve", () => {
    expect(setCurve(base(), "b", "ec/pwm2", C)).toEqual({
      value: { profile: "a", profiles: { a: { "ec/pwm1": C }, b: { "ec/pwm2": C } } },
    });
    expect(setCurve(base(), "zz", "ec/pwm2", C)).toEqual({ error: "No such profile." });
  });

  it("PP7 removeCurve", () => {
    expect(removeCurve(base(), "a", "ec/pwm1")).toEqual({ value: { profile: "a", profiles: { a: {}, b: {} } } });
    expect(removeCurve(base(), "a", "nope")).toEqual({ value: base() });
    expect(removeCurve(base(), "zz", "ec/pwm1")).toEqual({ error: "No such profile." });
  });

  it("rename keeps key order and follows the active profile", () => {
    const r = renameProfile(base(), "a", "x");
    if (!("value" in r)) throw new Error(r.error);
    expect(Object.keys((r.value as { profiles: object }).profiles)).toEqual(["x", "b"]);
    expect((r.value as { profile: string }).profile).toBe("x");
  });

  it("copy is deep", () => {
    const r = copyProfile(base(), "a", "c");
    if (!("value" in r)) throw new Error(r.error);
    const profiles = (r.value as { profiles: { a: Table; c: Table } }).profiles;
    profiles.c["ec/pwm1"].points[0][1] = 99;
    expect(profiles.a["ec/pwm1"].points[0][1]).toBe(0);
  });

  it("no function mutates its input", () => {
    const input = base();
    const snapshot = structuredClone(input);
    switchProfile(input, "b");
    addProfile(input, "c");
    copyProfile(input, "a", "c");
    renameProfile(input, "a", "x");
    deleteProfile(input, "b");
    setCurve(input, "b", "ec/pwm2", C);
    removeCurve(input, "a", "ec/pwm1");
    expect(input).toEqual(snapshot);
  });
});
