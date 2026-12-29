import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// https://vitejs.dev/config/
export default defineConfig({
  plugins: [react()],
  // Base path set to relative so it works out-of-the-box on github.io/<repo>/ subpaths
  base: './',
  server: {
    host: process.env.VITE_DEV_HOST || '127.0.0.1',
    port: 5173,
    allowedHosts: (process.env.VITE_ALLOWED_HOSTS || 'localhost,127.0.0.1').split(',')
  }
})
