/// <reference types="vitest/config" />
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// In development the admin API is proxied; in production nginx does the same (web/nginx.conf).
const admin = process.env.TS_ADMIN_URL ?? "http://127.0.0.1:9930";

export default defineConfig({
  plugins: [react()],
  server: { proxy: { "/api": admin, "/readyz": admin } },
  preview: { proxy: { "/api": admin, "/readyz": admin } },
  test: { globals: true, environment: "jsdom", setupFiles: "./src/setup.ts", include: ["src/**/*.test.{ts,tsx}"], restoreMocks: true },
});
