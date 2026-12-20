import { defineConfig, devices } from "@playwright/test";

// End to end against a real stack: real API, real PostgreSQL with pgvector, real Parquet, real built UI.
//
//   TANT_E2E_BASE_URL=http://localhost:8080   an already-running deployment
//   (unset)                                   start the API and `vite preview` here; needs a seeded database
//                                             and TANT_* env for the API (TANT_PYTHON picks the interpreter)
// TANT_E2E_TOKEN is the read token.
const external = process.env.TANT_E2E_BASE_URL;
const python = process.env.TANT_PYTHON ?? "python";

export default defineConfig({
  testDir: "./e2e",
  retries: process.env.CI ? 1 : 0,
  timeout: 120_000,
  workers: 1,
  use: { baseURL: external ?? "http://127.0.0.1:4174", trace: "retain-on-failure" },
  projects: [
    { name: "desktop", use: { ...devices["Desktop Chrome"] } },
    { name: "phone", use: { ...devices["Pixel 7"] } },
  ],
  webServer: external
    ? undefined
    : [
        {
          command: `${python} -m tant serve --port 8017`,
          cwd: "..",
          url: "http://127.0.0.1:8017/readyz",
          reuseExistingServer: !process.env.CI,
          timeout: 180_000,
          env: { TANT_LOG_LEVEL: "WARNING", TANT_PLANNER: "rules" },
        },
        {
          command: "npm run build && npm run preview", // preview serves dist: build first so the test sees this code
          url: "http://127.0.0.1:4174",
          reuseExistingServer: !process.env.CI,
          env: { TANT_API_URL: "http://127.0.0.1:8017" },
        },
      ],
});
