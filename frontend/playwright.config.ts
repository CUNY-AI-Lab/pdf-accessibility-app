import { defineConfig } from "@playwright/test";

const port = 4179;

// Runs the built app against the made-up API in e2e/app.ts. CI's container
// already has the Chromium that this exact Playwright version uses.
export default defineConfig({
  testDir: "e2e",
  fullyParallel: true,
  forbidOnly: Boolean(process.env.CI),
  reporter: "line",
  use: {
    baseURL: `http://localhost:${port}`,
    contextOptions: { reducedMotion: "reduce" },
  },
  webServer: {
    command: `node node_modules/vite/bin/vite.js preview --port ${port} --strictPort`,
    url: `http://localhost:${port}`,
  },
});
