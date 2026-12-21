import { defineConfig } from '@playwright/test';

// Browser tests for the web UI. `pnpm run test:e2e` builds web/dist, then Playwright starts
// tests/e2e/fixture_server.py: synthetic iPhone backups + a throw-away vault in a temp dir,
// never ~/.liwechat. Uses the locally installed Google Chrome (no browser download); set
// PW_CHANNEL=chromium after `npx playwright install chromium` to use Playwright's own build.
const PORT = Number(process.env.E2E_PORT || 18797);

export default defineConfig({
  testDir: './e2e',
  timeout: 60_000,
  expect: { timeout: 10_000 },
  fullyParallel: false,
  workers: 1, // the tests share one fixture vault
  retries: 0,
  reporter: [['list']],
  use: {
    baseURL: `http://127.0.0.1:${PORT}`,
    channel: process.env.PW_CHANNEL || 'chrome',
    headless: true,
    locale: 'zh-CN',
    viewport: { width: 1280, height: 900 },
    trace: 'retain-on-failure',
  },
  webServer: {
    command: `uv run python ../tests/e2e/fixture_server.py --port ${PORT} --manifest e2e/.fixtures.json`,
    url: `http://127.0.0.1:${PORT}/api/health`,
    reuseExistingServer: false,
    // Stop the fixture server with SIGTERM (not SIGKILL) so it deletes its temp folder.
    gracefulShutdown: { signal: 'SIGTERM', timeout: 10_000 },
    timeout: 120_000,
    stdout: 'pipe',
    stderr: 'pipe',
  },
});
