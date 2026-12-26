// The real page, served to the real app, with two additions that only a test needs:
// a driver script (the test can look at the page and click), and a recorder around invoke()
// (the test sees what the page asked for, and can answer the system's own dialogs).
import { fileURLToPath } from 'node:url'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'

const here = fileURLToPath(new URL('.', import.meta.url))
const app = fileURLToPath(new URL('../../app/', import.meta.url))
const react = createRequire(app + 'package.json')('@vitejs/plugin-react')

export function config(port, routes) {
  return {
    root: app,
    configFile: false,
    logLevel: 'error',
    clearScreen: false,
    cacheDir: process.env.STOPTEST_VITE_CACHE || undefined,
    optimizeDeps: {
      exclude: ['@tauri-apps/api', '@tauri-apps/plugin-dialog', '@tauri-apps/plugin-opener', '@tauri-apps/plugin-shell'],
      include: ['react', 'react-dom', 'react-dom/client', 'react/jsx-runtime', 'react/jsx-dev-runtime']
    },
    server: { port, strictPort: true, hmr: false, watch: null },
    plugins: [
      (react.default ?? react)(),
      {
        name: 'stop-delete-driver',
        enforce: 'pre',
        configureServer(server) { server.middlewares.use(routes) },
        transform(code, id) {
          if (/@tauri-apps\/api\/core\.js/.test(id)) {
            return code.replaceAll('window.__TAURI_INTERNALS__.invoke(', 'window.__driverInvoke(')
          }
        },
        transformIndexHtml() {
          return [{ tag: 'script', injectTo: 'head-prepend', children: readFileSync(here + 'driver.js', 'utf8') }]
        }
      }
    ]
  }
}
