import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

export default defineConfig({
  resolve: {
    alias: { "@": fileURLToPath(new URL("./", import.meta.url)) },
  },
  test: {
    include: ["tests/**/*.test.{ts,tsx}"],
    environment: "node",
    setupFiles: ["tests/setup-charts.tsx", "tests/setup-styles.ts"],
    // Config page tests render a whole tab of MUI controls in jsdom: about 2-3 s alone, past 5 s when the full
    // suite shares a loaded host. 15 s still fails a test that hangs.
    testTimeout: 15000,
  },
});
