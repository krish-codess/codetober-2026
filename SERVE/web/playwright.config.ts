import { defineConfig, devices } from "@playwright/test";

// End to end against a real proxy in front of a real primary and two replicas, through the built UI.
//
//   TS_E2E_BASE_URL=http://127.0.0.1:8080   an already-running deployment (docker compose)
//   (unset)                                 build and `vite preview` here, proxying to TS_ADMIN_URL
//                                           (default http://127.0.0.1:9930: start the proxy first)
// TS_E2E_TOKEN is the viewer token.
const external = process.env.TS_E2E_BASE_URL;

export default defineConfig({
  testDir: "./e2e",
  retries: process.env.CI ? 1 : 0,
  timeout: 60_000,
  workers: 1,
  use: { baseURL: external ?? "http://127.0.0.1:4175", trace: "retain-on-failure" },
  projects: [
    { name: "desktop", use: { ...devices["Desktop Chrome"] } },
    { name: "phone", use: { ...devices["Pixel 7"] } },
  ],
  webServer: external
    ? undefined
    : {
        command: "npm run build && npm run preview", // preview serves dist: build first so the test sees this code
        url: "http://127.0.0.1:4175",
        reuseExistingServer: !process.env.CI,
        timeout: 180_000,
      },
});
