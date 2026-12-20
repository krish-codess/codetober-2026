import { expect, test } from "@playwright/test";

// The primary journey against a real stack: sign in, value a car, read why, check the comparables, then a car the
// model should refuse, then the model's report card. Runs on a desktop and a phone viewport.
const token = process.env.CARPRICE_E2E_TOKEN ?? "dev-only-token-change-me";

test("value a car, see why, see comparables, then a car the model refuses", async ({ page }, info) => {
  await page.goto("/");
  await page.getByLabel("Access token").fill(token);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("heading", { name: "Your car" })).toBeVisible();

  await page.getByLabel("Make").fill("toyota");
  await page.getByLabel("Model and trim").fill("camry le");
  await page.getByLabel("Model year").fill("2015");
  await page.getByLabel("Mileage").fill("80000");
  await page.getByLabel("Condition").selectOption("good");
  await page.getByLabel("Model and trim").press("Enter"); // keyboard submit
  const result = page.getByRole("heading", { name: /^About \$[\d,]+/ });
  await expect(result).toBeVisible({ timeout: 30_000 });
  await expect(result).toBeFocused();
  await expect(page.getByText("Within what the model knows")).toBeVisible();
  const drivers = page.getByRole("table", { name: /Every factor/ });
  await expect(drivers.getByRole("rowheader", { name: "Age", exact: true })).toBeVisible();
  await expect(page.getByRole("table", { name: /Real listings/ }).getByRole("row").nth(1)).toBeVisible();
  // nothing overflows the viewport sideways on a phone; wide tables scroll inside themselves
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(overflow).toBeLessThanOrEqual(0);
  await page.screenshot({ path: `../docs/screenshots/valuation-${info.project.name}.png`, fullPage: true });

  await page.getByLabel("Make").fill("lamborghini");
  await page.getByLabel("Model and trim").fill("aventador");
  await page.getByLabel("Model year").fill("2019");
  await page.getByLabel("Mileage").fill("3000");
  await page.getByRole("button", { name: "Value this car" }).click();
  await expect(page.getByRole("heading", { name: "No estimate for this car" })).toBeVisible();
  await expect(page.getByText("(refuses an estimate)").first()).toBeVisible();
  await page.screenshot({ path: `../docs/screenshots/refused-${info.project.name}.png`, fullPage: true });

  await page.getByRole("button", { name: "How good is the model?" }).click();
  await expect(page.getByRole("table", { name: /Test error/ })).toBeVisible();
  await expect(page.getByRole("table", { name: /Typical miss by actual price/ })).toBeVisible();
  await page.screenshot({ path: `../docs/screenshots/report-${info.project.name}.png`, fullPage: true });
});
