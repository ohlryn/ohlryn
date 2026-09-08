/// <reference types="vitest/config" />
import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), 'OHLRYN_')
  const apiTarget = env.OHLRYN_MONITOR_API_TARGET || 'http://127.0.0.1:8000'
  const proxy = {
    '/api': {
      target: apiTarget,
      changeOrigin: false,
      ws: true,
    },
  }

  return {
    plugins: [react()],
    server: { proxy },
    preview: { proxy },
    test: {
      globals: true,
      environment: 'happy-dom',
      setupFiles: './src/test/setup.ts',
    },
  }
})
