import { defineConfig, devices } from '@playwright/test';

// Runs against the built static site (npm run build first), served the way a CDN would serve it.
export default defineConfig({
	testDir: './tests',
	timeout: 90_000,
	expect: { timeout: 30_000 },
	workers: 1,
	retries: process.env.CI ? 1 : 0,
	reporter: 'list',
	use: { baseURL: 'http://127.0.0.1:4173' },
	webServer: {
		command: 'npx --yes serve@14 build -l 4173',
		url: 'http://127.0.0.1:4173',
		reuseExistingServer: !process.env.CI,
		timeout: 180_000
	},
	projects: [
		{ name: 'desktop', use: { ...devices['Desktop Chrome'] } },
		{ name: 'phone', use: { ...devices['Pixel 7'] } }
	]
});
