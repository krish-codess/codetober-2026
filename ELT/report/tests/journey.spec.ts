import { expect, test, type Page } from '@playwright/test';

// The primary journey on the built static site: land on the headline comparison, follow one
// item's price through the years, then compare a city with its official CPI, including the
// partial-data and discontinued-series states. Runs at desktop and phone widths.

const errors: string[] = [];

test.beforeEach(async ({ page }) => {
	errors.length = 0;
	page.on('pageerror', (e) => errors.push(e.message));
});

test.afterEach(() => {
	expect(errors, 'uncaught errors in the page').toEqual([]);
});

async function ready(page: Page) {
	// Evidence shows skeletons while a query runs in the browser; wait for them to clear
	await expect(page.locator('[role="status"], .animate-pulse')).toHaveCount(0, { timeout: 60_000 });
}

async function choose(page: Page, title: string, option: RegExp | string, keyboard = false) {
	const trigger = page.getByRole('combobox').filter({ hasText: title });
	if (keyboard) {
		await trigger.focus();
		await page.keyboard.press('Enter');
	} else {
		await trigger.click();
	}
	const search = page.getByPlaceholder(title);
	await search.fill(typeof option === 'string' ? option : option.source.replace(/\\/g, ''));
	const wanted = page.getByRole('option', { name: option }).first();
	await expect(wanted).toBeVisible();
	if (keyboard) {
		// the current choice stays pinned at the top of the filtered list
		for (let i = 0; i < 5 && (await wanted.getAttribute('data-selected')) !== 'true'; i++) {
			await page.keyboard.press('ArrowDown');
		}
		await page.keyboard.press('Enter');
	} else {
		await wanted.click();
	}
	await page.keyboard.press('Escape');
	await ready(page);
}

async function fitsTheViewport(page: Page) {
	const overflow = await page.evaluate(
		() => document.documentElement.scrollWidth - document.documentElement.clientWidth
	);
	expect(overflow, 'horizontal overflow in px').toBeLessThanOrEqual(1);
}

test('home shows the national comparison and how current it is', async ({ page }) => {
	await page.goto('/');
	await ready(page);
	await expect(page.getByRole('heading', { name: 'National chains against the official CPI' })).toBeVisible();
	await expect(page.getByText(/^Built \w{3} \d/)).toBeVisible();
	await expect(page.getByText('Menu price index').first()).toBeVisible();
	// freshly built: the stale-data banner must not be showing
	await expect(page.getByText(/days old/)).toHaveCount(0);
	await expect(page.locator('canvas, svg.echarts, [data-testid="chart"]').first()).toBeVisible();
	await fitsTheViewport(page);
});

test('a stale site says so in the browser', async ({ page }) => {
	// same static files, read three months later
	await page.clock.setFixedTime(new Date(Date.now() + 90 * 86_400_000));
	await page.goto('/');
	await ready(page);
	await expect(page.getByText(/These numbers are \d+ days old/)).toBeVisible();
});

test('an item keeps one timeline through price changes', async ({ page }) => {
	await page.goto('/items');
	await ready(page);
	// default restaurant is a real chain; its most-changed item is preselected
	await expect(page.getByRole('heading', { level: 2 }).first()).toContainText('Chipotle');
	await expect(page.getByText('Latest price')).toBeVisible();
	await expect(page.getByText(/price up or down/)).toBeVisible();
	const table = page.getByRole('table').first();
	await expect(table).toContainText('first seen');
	await expect(table).toContainText(/▲|▼/);

	// switch restaurant with the keyboard only
	await choose(page, 'Restaurant', 'McDonald', true);
	await expect(page.getByRole('heading', { level: 2 }).first()).toContainText("McDonald's");
	await fitsTheViewport(page);
});

test('cities: full, partial and discontinued official series are each explained', async ({ page }) => {
	await page.goto('/cities');
	await ready(page);
	await expect(page.getByText('synthetic').first()).toBeVisible();
	await expect(page.getByText(/Both series equal 100 in/)).toBeVisible();

	await choose(page, 'City', 'Houston');
	await expect(page.getByText('Partial official data.')).toBeVisible();

	await choose(page, 'City', 'Los Angeles');
	await expect(page.getByText(/The official series stops in/)).toBeVisible();
	await fitsTheViewport(page);
});

test('shrinkflation lists portion cuts with before and after', async ({ page }) => {
	await page.goto('/shrinkflation');
	await ready(page);
	await expect(page.getByText('Average rise in price per unit')).toBeVisible();
	await expect(page.getByRole('table').first()).toContainText('→');
	await fitsTheViewport(page);
});

test('every page is reachable from the home page by keyboard', async ({ page }) => {
	await page.goto('/');
	await ready(page);
	for (const name of ['Item timeline', 'Cities against CPI', 'Shrinkflation', 'Menu churn', 'Data quality and method']) {
		const link = page.getByRole('main').getByRole('link', { name });
		await link.focus();
		await expect(link).toBeFocused();
		await page.keyboard.press('Enter');
		await expect(page.getByRole('heading', { level: 1, name })).toBeVisible();
		await page.goBack();
	}
});
