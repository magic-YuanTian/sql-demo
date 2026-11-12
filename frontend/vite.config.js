import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  server: {
    port: 3504,
    // Reached through the public reverse tunnel, so accept any Host header.
    allowedHosts: true,
    proxy: {
      '/api': { target: 'http://127.0.0.1:5094', changeOrigin: true },
    },
  },
})
