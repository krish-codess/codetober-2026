import { defineConfig, devices } from "@playwright/test";

// End to end against a real stack: real API, real PostgreSQL, a real trained model, real built UI.
//
// Two ways to point it at one:
//   CARPRICE_E2E_BASE_URL=http://localhost:8080   an already-running deployment (what CI does)
//   (unset)                                     start the API and `vite preview` here; needs a seeded
//                                               database and CARPRICE_* env for the API.
// Either way CARPRICE_E2E_TOKEN must be the read token.
const external = process.env.CARPRICE_E2E_BASE_URL;
const python = process.env.CARPRICE_PYTHON ?? "python";

export default defineConfig({
  testDir: "./e2e",
  retries: process.env.CI ? 1 : 0,
  timeout: 90_000,
  use: { baseURL: external ?? "http://127.0.0.1:4174", trace: "retain-on-failure" },
  projects: [
    { name: "desktop", use: { ...devices["Desktop Chrome"] } },
    { name: "phone", use: { ...devices["Pixel 7"] } },
  ],
  webServer: external
    ? undefined
    : [
        {
          command: `${python} -m carprice serve --port 8018`,
          cwd: "..",
          url: "http://127.0.0.1:8018/readyz",
          reuseExistingServer: !process.env.CI,
          timeout: 120_000,
          env: { CARPRICE_LOG_LEVEL: "WARNING" },
        },
        {
          command: "npm run preview",
          url: "http://127.0.0.1:4174",
          reuseExistingServer: !process.env.CI,
          env: { CARPRICE_API_URL: "http://127.0.0.1:8018" },
        },
      ],
});
