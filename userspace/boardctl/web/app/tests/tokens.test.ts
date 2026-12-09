import { describe, expect, it } from "vitest";
import { COLOR, SCHEME, cssGradient, loadBand, tempBand, tint } from "@/lib/tokens";
import { fmtC, fmtDuration, fmtInt, fmtMhz, fmtPct, fmtRatio, fmtRpm, fmtSigned, fmtW } from "@/lib/format";
import { theme } from "@/components/theme";

describe("tokens", () => {
  it("tempBand boundaries", () => {
    expect(tempBand(44.9)).toEqual({ band: "cool", color: COLOR.cyan });
    expect(tempBand(45)).toEqual({ band: "normal", color: COLOR.green });
    expect(tempBand(59.9)).toEqual({ band: "normal", color: COLOR.green });
    expect(tempBand(60)).toEqual({ band: "warm", color: COLOR.amber });
    expect(tempBand(75)).toEqual({ band: "hot", color: COLOR.orange });
    expect(tempBand(84.9)).toEqual({ band: "hot", color: COLOR.orange });
    expect(tempBand(85)).toEqual({ band: "critical", color: COLOR.red });
  });

  it("loadBand bands and colours share one green to red gradient", () => {
    expect(loadBand(0.3)).toEqual({ band: "low", color: COLOR.green, gradient: "load" });
    expect(loadBand(0.7)).toEqual({ band: "busy", color: COLOR.amber, gradient: "load" });
    expect(loadBand(0.9)).toEqual({ band: "high", color: COLOR.orange, gradient: "load" });
    expect(loadBand(0.98)).toEqual({ band: "limit", color: COLOR.red, gradient: "load" });
  });

  it("every colour is a CSS variable reference, and the two schemes share their keys", () => {
    expect(COLOR.cyan).toBe("var(--bc-cyan)");
    expect(Object.keys(SCHEME.dark).sort()).toEqual(Object.keys(SCHEME.light).sort());
    expect(Object.keys(SCHEME.light).sort()).toEqual(Object.keys(SCHEME.dark).sort());
  });

  it("loadBand boundaries", () => {
    expect(loadBand(0.59)).toMatchObject({ band: "low", gradient: "load" });
    expect(loadBand(0.6)).toMatchObject({ band: "busy", gradient: "load" });
    expect(loadBand(0.85)).toMatchObject({ band: "high", gradient: "load" });
    expect(loadBand(0.97)).toMatchObject({ band: "limit", gradient: "load" });
  });

  it("cssGradient and tint", () => {
    expect(cssGradient("power")).toBe("linear-gradient(90deg, var(--bc-cyan) 0%, var(--bc-violet) 100%)");
    expect(cssGradient("load")).toBe("linear-gradient(90deg, var(--bc-green) 0%, var(--bc-amber) 60%, var(--bc-red) 100%)");
    expect(cssGradient("heat", 0)).toBe("linear-gradient(0deg, var(--bc-green) 0%, var(--bc-amber) 55%, var(--bc-red) 100%)");
    expect(tint(COLOR.green, 0.16)).toBe("color-mix(in srgb, var(--bc-green) 16%, transparent)");
  });
});

describe("format", () => {
  it("every row of the table in 1.4", () => {
    expect(fmtInt(8837)).toBe("8,837");
    expect(fmtW(19.62)).toBe("20 W");
    expect(fmtC(44.0)).toBe("44 °C");
    expect(fmtPct(36.4)).toBe("36%");
    expect(fmtRpm(2433)).toBe("2,433 rpm");
    expect(fmtMhz(3090)).toBe("3,090 MHz");
    expect(fmtSigned(180, " MHz")).toBe("+180 MHz");
    expect(fmtSigned(-200, " MHz")).toBe("−200 MHz");
    expect(fmtSigned(0, " MHz")).toBe("0 MHz");
    expect(fmtDuration(5939)).toBe("98 h 59 min");
    expect(fmtDuration(45)).toBe("45 min");
    expect(fmtDuration(-3)).toBe("—");
    expect(fmtRatio(9, 110, " W")).toBe("9 W of 110 W");
    expect(fmtRatio(null, 275, " W")).toBe("— of 275 W");
    expect(fmtW("x")).toBe("—");
  });
});

describe("theme", () => {
  it("palette, shape and typography match section 1.5", () => {
    expect(theme.colorSchemes.dark?.palette.primary.main).toBe("#4CC9F0");
    expect(theme.colorSchemes.dark?.palette.background.default).toBe("#0A0E14");
    expect(theme.colorSchemes.dark?.palette.background.paper).toBe("#111722");
    expect(theme.shape.borderRadius).toBe(12);
    expect(theme.typography.h4.fontVariantNumeric).toBe("tabular-nums");
  });
});
