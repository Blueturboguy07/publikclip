import { fileURLToPath } from 'node:url'
import { execFile } from 'node:child_process'
import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'

// `npm run dev` in a plain browser has no Rust side. This answers the one read the
// home screen needs with the same Python the app runs. It exists in the dev server only.
const deskBridge = (): Plugin => ({
  name: 'desk-bridge',
  apply: 'serve',
  configureServer(server) {
    server.middlewares.use('/__desk', (_req, res) => {
      const src = fileURLToPath(new URL('../autoclip/src', import.meta.url))
      execFile(
        'python3',
        ['-B', '-m', 'autoclip.desk'],
        { env: { ...process.env, PYTHONPATH: src }, maxBuffer: 32 * 1024 * 1024 },
        (err, stdout) => {
          res.statusCode = err ? 500 : 200
          res.setHeader('content-type', 'application/json')
          res.end(err ? '{}' : stdout)
        }
      )
    })
  }
})

// Tauri expects a fixed dev port and no auto-open.
export default defineConfig({
  plugins: [react(), deskBridge()],
  clearScreen: false,
  server: {
    port: 1430,
    strictPort: true
  },
  build: {
    target: 'es2022',
    rollupOptions: {
      input: {
        // the main window
        main: fileURLToPath(new URL('./index.html', import.meta.url)),
        // the Sign in with publik window, opened by the Rust side before main
        gate: fileURLToPath(new URL('./gate.html', import.meta.url))
      }
    }
  }
})
