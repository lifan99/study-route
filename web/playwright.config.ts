import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './tests/browser',
  timeout: 20_000,
  use: { baseURL: 'http://127.0.0.1:4183', headless: true },
  webServer: {
    command: 'npm run dev -- --port 4183 --strictPort',
    url: 'http://127.0.0.1:4183',
    timeout: 25_000,
  },
});
