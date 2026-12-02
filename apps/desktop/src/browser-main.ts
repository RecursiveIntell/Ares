// Browser-only boot path. Do not evaluate Desktop stores until the adapter
// and the existing exact-origin dashboard launch session are both ready.
import { initializeDashboardBootstrap } from '../../../web/src/lib/dashboard-bootstrap'

import { installBrowserDesktopHost } from './lib/browser-desktop-host'

async function boot() {
  await initializeDashboardBootstrap()
  installBrowserDesktopHost()

  if (window.__HERMES_AUTH_REQUIRED__) {
    await window.hermesDesktop.api({ path: '/api/auth/me' })
  }

  await import('./main')
}

void boot().catch((error: unknown) => {
  const root = document.getElementById('root')

  if (root) {
    root.textContent = error instanceof Error ? error.message : 'Browser Desktop could not start.'
  }
})
