import { defineConfig } from 'vitest/config'

// Vitest runs in node only (docs/adr/0038 §Left alone: no component tests in a
// DOM). It tests pure modules and src/architecture.test.ts; rendered
// behaviour, the React hooks' adapters included, is the Playwright suite's.
// `include` is narrow on purpose: the default would also collect e2e/*.spec.ts.
export default defineConfig({
  test: {
    environment: 'node',
    include: ['src/**/*.test.ts'],
  },
})
