import { defineConfig } from 'vitest/config';
import { resolve } from 'path';

// The dashboard shows Czech local times; pin the test clock to the house's time zone so
// results don't depend on the machine (CI runs in UTC). Workers inherit this env.
process.env.TZ = 'Europe/Prague';

export default defineConfig({
  test: {
    globals: true,
    environment: 'jsdom',
    include: [
      'src/__tests__/**/*.test.ts',
      'src/ui/components/**/*.test.ts',
      'tests/unit/**/*.test.ts',
      'tests/integration/**/*.test.ts',
    ],
    setupFiles: ['./src/__tests__/setup.ts'],
    coverage: {
      // Vitest 4 dropped coverage.all: list sources so untested files still count.
      include: ['src/**/*.ts'],
      reportsDirectory: './coverage',
      reporter: ['text', 'html', 'clover', 'lcov'],
    },
  },
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src')
    }
  },

  define: {
    'import.meta.env.VITE_VERSION': JSON.stringify(process.env.npm_package_version || '2.0.0')
  }
});
