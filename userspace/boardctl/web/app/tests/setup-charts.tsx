import { vi } from "vitest";
import type { ReactNode } from "react";

type S = { label?: string; data?: unknown[] };
const pick = (series: S[] | undefined) => JSON.stringify((series ?? []).map((s) => ({ label: s.label, data: s.data })));

vi.mock("@mui/x-charts/Gauge", () => ({
  Gauge: (p: { value?: number | null; valueMin?: number; valueMax?: number; text?: unknown; "aria-label"?: string; children?: ReactNode }) => (
    <div data-testid="gauge" aria-label={p["aria-label"]} data-value={p.value ?? ""} data-min={p.valueMin} data-max={p.valueMax}
      data-text={typeof p.text === "function" ? String(p.text({ value: p.value, valueMin: p.valueMin, valueMax: p.valueMax })) : String(p.text ?? "")}>
      {p.children}
    </div>
  ),
}));
vi.mock("@mui/x-charts/LineChart", () => ({
  LineChart: (p: { xAxis?: { data?: unknown[] }[]; yAxis?: { min?: number; max?: number }[]; series?: S[]; sx?: object; children?: ReactNode }) => (
    <div data-testid="line" data-x={JSON.stringify(p.xAxis?.[0]?.data ?? [])} data-series={pick(p.series)}
      data-ymin={p.yAxis?.[0]?.min ?? ""} data-ymax={p.yAxis?.[0]?.max ?? ""} data-sx={JSON.stringify(Object.keys(p.sx ?? {}))}>{p.children}</div>
  ),
}));
vi.mock("@mui/x-charts/SparkLineChart", () => ({
  SparkLineChart: (p: { data: unknown[]; color?: unknown; plotType?: string; yAxis?: { min?: number; max?: number }; sx?: object }) => (
    <div data-testid="spark" data-values={JSON.stringify(p.data)} data-color={String(p.color ?? "")} data-plot={p.plotType ?? "line"}
      data-ymin={p.yAxis?.min ?? ""} data-ymax={p.yAxis?.max ?? ""} data-sx={JSON.stringify(Object.keys(p.sx ?? {}))} />
  ),
}));
vi.mock("@mui/x-charts/BarChart", () => ({
  BarChart: (p: { xAxis?: { data?: unknown[] }[]; yAxis?: { data?: unknown[]; max?: number; colorMap?: unknown }[]; series?: S[]; children?: ReactNode }) => (
    <div data-testid="bar" data-x={JSON.stringify(p.xAxis?.[0]?.data ?? [])} data-y={JSON.stringify(p.yAxis?.[0]?.data ?? [])} data-series={pick(p.series)} data-ymax={p.yAxis?.[0]?.max ?? ""} data-colormap={JSON.stringify(p.yAxis?.[0]?.colorMap ?? null)}>{p.children}</div>
  ),
}));
vi.mock("@mui/x-charts/PieChart", () => ({
  PieChart: (p: { series: { data: { label?: string; value: number }[] }[] }) => (
    <div data-testid="pie" data-series={JSON.stringify(p.series[0].data.map((d) => ({ label: d.label, value: d.value })))} />
  ),
}));
vi.mock("@mui/x-charts/ChartsReferenceLine", () => ({
  ChartsReferenceLine: (p: { x?: unknown; y?: unknown; label?: string }) => (
    <span data-testid="refline" data-axis={p.y !== undefined ? "y" : "x"} data-value={String(p.y ?? p.x)} data-label={p.label ?? ""} />
  ),
}));
