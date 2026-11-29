import { defineConfig, devices } from '@playwright/test';
const url = process.env.DISPATCH_ACCEPTANCE_URL || '';
const forbidden = [49977, 5173, 59977, 6688, 4222, 9420];
if (!url.startsWith('http://127.0.0.1:')) throw new Error('DISPATCH_ACCEPTANCE_URL must be an isolated loopback origin');
const port = Number(new URL(url).port);
if (forbidden.includes(port)) throw new Error(`DISPATCH_ACCEPTANCE_URL uses a reserved port: ${port}`);
export default defineConfig({
  testDir: './src/frontend/e2e',
  testMatch: 'dispatch-ledger.spec.ts',
  fullyParallel: false,
  workers: 1,
  retries: 0,
  timeout: 240_000,
  reporter: [['line']],
  use: {
    baseURL: url,
    headless: true,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    actionTimeout: 20_000,
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'], viewport: { width: 1440, height: 1000 } } }],
});
