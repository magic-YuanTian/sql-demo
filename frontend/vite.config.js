import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  server: {
    // Local development only. Never expose this server to the internet: a Vite
    // development server can read project files and run code on request. The
    // public demo serves the built files in dist/ instead (npm run build).
    host: "127.0.0.1",
    port: 5173,
    proxy: {
      '/api': { target: 'http://127.0.0.1:5094', changeOrigin: true },
    },
  },
})
