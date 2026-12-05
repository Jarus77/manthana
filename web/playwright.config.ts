import { defineConfig } from '@playwright/test'

const port = 3194
export default defineConfig({
  testDir: './e2e',
  use: { baseURL: `http://127.0.0.1:${port}`, channel: 'chromium' },
  webServer: {
    command: `npx next dev --hostname 127.0.0.1 --port ${port}`,
    cwd: __dirname,
    url: `http://127.0.0.1:${port}/rooms`,
    env: { NEXT_PUBLIC_MANTHANA_MOCK: '0' },
    reuseExistingServer: false,
    timeout: 90_000,
  },
})
