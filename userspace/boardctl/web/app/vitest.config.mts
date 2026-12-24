import { fileURLToPath } from "node:url";
import { configDefaults, defineConfig } from "vitest/config";

export default defineConfig({
  resolve: {
    alias: { "@": fileURLToPath(new URL("./", import.meta.url)) },
  },
  test: {
    // The last line of each run: passed and failed, as every other suite of the workspace ends.
    reporters: [...configDefaults.reporters, "./tests/result-line.mjs"],
    include: ["tests/**/*.test.{ts,tsx}"],
    environment: "node",
    setupFiles: ["tests/setup-charts.tsx", "tests/setup-styles.ts"],
    // Config page tests render a whole tab of MUI controls in jsdom: about 2-3 s alone, past 5 s when the full
    // suite shares a loaded host. 15 s still fails a test that hangs.
    testTimeout: 15000,
  },
});
