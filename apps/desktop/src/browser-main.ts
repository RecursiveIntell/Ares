// Browser-only boot path. Do not evaluate Desktop stores until the adapter
// and the existing exact-origin dashboard launch session are both ready.
import { initializeDashboardBootstrap } from '../../../web/src/lib/dashboard-bootstrap'
import { installBrowserDesktopHost } from './lib/browser-desktop-host'

async function boot() {
  if (!['127.0.0.1', '[::1]', 'localhost'].includes(location.hostname)) {
    throw new Error('This Desktop browser preview can only run on the same computer as Ares.')
  }
  await initializeDashboardBootstrap()
  installBrowserDesktopHost()
  await import('./main')
}

void boot().catch((error: unknown) => {
  const root = document.getElementById('root')
  if (root) root.textContent = error instanceof Error ? error.message : 'Browser Desktop could not start.'
})
