import react from '@vitejs/plugin-react'
import { defineConfig } from 'vitest/config'

export default defineConfig({
  plugins: [react()],
  test: {
    include: ['tests/**/*.test.{ts,tsx}'],
    exclude: ['tests/runhelp.test.ts'],
    setupFiles: ['tests/setup.ts'],
    environment: 'node',
    // several full screens in one test take longer than 5 s on a busy machine
    testTimeout: 30_000,
    maxWorkers: 2,
    minWorkers: 1,
    env: { TZ: 'UTC' }
  }
})
