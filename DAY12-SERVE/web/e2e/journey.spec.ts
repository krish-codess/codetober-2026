import { spawn } from "node:child_process";
import { expect, test } from "@playwright/test";

const token = process.env.TS_E2E_TOKEN ?? "change-me-viewer-token-0123456789";

test("an operator signs in, reads pool health and lag, and inspects a client", async ({ page }, info) => {
  await page.goto("/");
  await page.getByLabel("Admin API token").fill(token);
  await page.getByRole("button", { name: "Sign in" }).click();

  // The real cluster: ten sockets over a primary and two replicas, all up.
  await expect(page.getByText("Server sockets")).toBeVisible();
  const sockets = page.locator(".tile", { hasText: "Server sockets" });
  await expect(sockets.locator(".tile-value")).toHaveText("10");
  for (const name of ["primary", "replica1", "replica2"]) {
    const row = page.getByRole("row", { name: new RegExp(`^${name}`) });
    await expect(row.getByText("up", { exact: true })).toBeVisible();
  }
  // replica2 applies WAL 3 s late on purpose: its staleness is known and over the 1 s default.
  await expect(page.getByRole("row", { name: /^replica2/ }).getByText(/over default/)).toBeVisible({ timeout: 10_000 });

  await page.getByText("Routing and retries").click();
  await expect(page.getByText("Reads served by a replica")).toBeVisible();

  // Nothing scrolls sideways except the tables' own scroll areas.
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(overflow).toBeLessThanOrEqual(0);
  await page.screenshot({ path: `../docs/evidence/dashboard-${info.project.name}.png`, fullPage: true });

  // A real client mid-statement through the proxy: it shows up as active, and the viewer may look but not disconnect it.
  const sleeper = spawn(process.env.TS_E2E_PSQL ?? "psql", ["-X", "-c", "select pg_sleep(20)"], {
    env: { ...process.env, PGHOST: "127.0.0.1", PGPORT: process.env.TS_E2E_PROXY_PORT ?? "6432", PGUSER: "app", PGDATABASE: "shop", PGPASSWORD: process.env.TS_E2E_CLIENT_PASSWORD ?? "app-client-password", PGAPPNAME: "e2e-sleeper" },
    stdio: "ignore",
  });
  try {
    await page.getByLabel("Phase").selectOption("active");
    const row = page.getByRole("row", { name: /e2e-sleeper/ });
    await expect(async () => {
      await page.getByRole("button", { name: "Refresh" }).click();
      await expect(row).toBeVisible({ timeout: 1_000 });
    }).toPass({ timeout: 15_000 });
    await expect(row).toContainText("select pg_sleep(?)"); // literals never leave the proxy
    await row.getByRole("button", { name: /^Inspect client/ }).click();
    await expect(page.getByRole("heading", { name: /^Client \d+/ })).toBeFocused();
    await page.getByRole("button", { name: "Disconnect client" }).click();
    await expect(page.getByRole("alert")).toContainText("needs the admin token");
  } finally {
    sleeper.kill();
  }

  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByLabel("Admin API token")).toBeVisible();
});
