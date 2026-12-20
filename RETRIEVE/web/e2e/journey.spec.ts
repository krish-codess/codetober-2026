import { expect, test } from "@playwright/test";

// The primary journey, on a desktop and on a phone, nothing mocked: sign in, ask a question that needs a join,
// read the answer with the SQL DuckDB ran and the highlighted rows behind it, then open the source table at the
// row the answer came from.

const token = process.env.TANT_E2E_TOKEN ?? "dev-only-token-change-me";
const shots = process.env.TANT_SCREENSHOTS; // a directory; set it to refresh docs/screenshots

test("from a question to the rows and SQL behind its answer", async ({ page }, testInfo) => {
  const shot = async (name: string) => {
    if (shots) await page.screenshot({ path: `${shots}/${testInfo.project.name}-${name}.png`, fullPage: true });
  };
  // The page itself never scrolls sideways; wide tables scroll inside their own region. On failure, name the culprits.
  const noSidewaysScroll = async () =>
    expect(
      await page.evaluate(() => {
        const w = document.documentElement.clientWidth;
        return [...document.querySelectorAll("body *")]
          .filter((el) => el.getBoundingClientRect().right > w + 1 && !el.closest(".scroll"))
          .map((el) => `${el.tagName.toLowerCase()}.${el.className}: ${el.textContent?.slice(0, 40)}`)
          .slice(0, 5);
      }),
    ).toEqual([]);

  await page.goto("/");
  await expect(page.getByRole("status")).toContainText("Enter an access token");
  await page.getByRole("textbox", { name: "Access token" }).fill(token);
  await page.keyboard.press("Enter");

  const question = "What was the combined segment revenue in 2023 of companies headquartered in Germany?";
  await page.getByRole("textbox", { name: "Question" }).fill(question);
  await page.getByLabel("Planner").selectOption("rules");
  await page.getByRole("button", { name: "Get answer" }).click();

  // focus moves to the result, so a keyboard or screen reader user lands on it
  await expect(page.getByRole("heading", { level: 3, name: "Answer", exact: true })).toBeFocused({ timeout: 60_000 });
  await expect(page.getByTestId("answer-value")).toContainText("thousands of USD");
  const sql = page.getByTestId("sql");
  await expect(sql).toContainText("JOIN read_parquet(table ");
  await expect(sql).toContainText("'Germany'");
  await expect(page.getByText("planned by rules")).toBeVisible();

  // the rows behind the answer, from both joined tables, with the columns the query used marked
  const evidence = page.getByRole("region", { name: "Evidence rows" });
  await expect(evidence).toHaveCount(2);
  await expect(evidence.first().locator("th.hl").first()).toContainText("▸");
  await expect(page.getByText("Used").first()).toBeVisible();
  await noSidewaysScroll();
  await shot("1-answer");

  // open the source table at the first contributing row
  await evidence.first().locator("tbody th button").first().click();
  await expect(page.getByRole("heading", { level: 2 })).toBeFocused();
  await expect(page.locator("tr.target")).toHaveCount(1);
  await expect(page.getByRole("region", { name: "Columns" })).toBeVisible();
  await noSidewaysScroll();
  await shot("2-source-table");
});
