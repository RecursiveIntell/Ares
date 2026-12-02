import type { HermesApiRequest, HermesConnection } from '@/global'

type Desktop = Window['hermesDesktop']
declare global {
  interface Window {
    __HERMES_AUTH_REQUIRED__?: boolean
    __HERMES_BASE_PATH__?: string
    __HERMES_SESSION_TOKEN__?: string
  }
}

export function installBrowserDesktopHost() {
  // Electron preload stays authoritative.
  if (window.hermesDesktop) return
  const host = window
  const gated = host.__HERMES_AUTH_REQUIRED__ === true
  const token = gated ? '' : (host.__HERMES_SESSION_TOKEN__ ?? '')
  const loopback = ['127.0.0.1', '[::1]', 'localhost'].includes(location.hostname)
  if (host.__HERMES_BASE_PATH__ || (!gated && (!loopback || !token))) {
    throw new Error('Open an authenticated Ares Desktop browser link at the gateway root.')
  }
  if (gated && !loopback && location.protocol !== 'https:') {
    throw new Error('Network access to Ares Desktop requires HTTPS.')
  }

  const requireLocalConnection = (connection?: string | null) => {
    if (connection && connection !== 'local') throw new Error('Other gateways are not wired in this preview.')
  }

  const api = async <T>(request: HermesApiRequest): Promise<T> => {
    requireLocalConnection(request.connectionId)
    const url = new URL(request.path, location.origin)
    if (url.origin !== location.origin || !url.pathname.startsWith('/api/') || url.hash) {
      throw new Error('Desktop browser requests must target this Ares gateway API.')
    }
    if (request.profile && !url.searchParams.has('profile')) url.searchParams.set('profile', request.profile)
    const headers = new Headers()
    if (!gated) headers.set('X-Hermes-Session-Token', token)
    let body: BodyInit | undefined
    if (request.upload) {
      const form = new FormData()
      form.set('file', new Blob([request.upload.bytes], { type: request.upload.contentType }), request.upload.filename)
      body = form
    } else if (request.body !== undefined) {
      headers.set('Content-Type', 'application/json')
      body = JSON.stringify(request.body)
    }
    const response = await fetch(url, {
      method: request.method ?? 'GET',
      headers,
      body,
      credentials: gated ? 'same-origin' : 'omit',
      redirect: 'error',
      cache: 'no-store',
      referrerPolicy: 'no-referrer',
      signal: AbortSignal.timeout(request.timeoutMs ?? 30_000)
    })
    if (!response.ok) throw new Error(`Ares gateway request failed (HTTP ${response.status})`)
    return await response.json() as T
  }

  const getGatewayWsUrl = async () => {
    const ws = new URL('/api/ws', location.origin)
    ws.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
    if (gated) {
      const { ticket } = await api<{ ticket?: string }>({ path: '/api/auth/ws-ticket', method: 'POST' })
      if (!ticket) throw new Error('Ares did not authorize a browser gateway connection.')
      ws.searchParams.set('ticket', ticket)
    } else {
      ws.searchParams.set('token', token)
    }
    return ws.toString()
  }
  const getConnection = async (profile?: string | null): Promise<HermesConnection> => ({
    baseUrl: location.origin,
    wsUrl: gated ? '' : await getGatewayWsUrl(),
    authMode: gated ? 'oauth' : 'token',
    token,
    isFullscreen: false,
    nativeOverlayWidth: 0,
    windowButtonPosition: null,
    mode: 'local',
    source: 'env',
    logs: [],
    profile: profile || undefined,
    sharedPrimary: true
  })
  const on = () => () => undefined
  const bridge: Partial<Desktop> = {
    api,
    getConnection,
    getGatewayWsUrl,
    getProfileRoutes: async (profiles) => profiles.map((profile) => ({
      connectionId: 'local', mode: 'local', profile, targetProfile: profile
    })),
    revalidateConnection: async () => ({ ok: true, rebuilt: false }),
    touchBackend: async () => ({ ok: true }),
    claimAmbientCue: async () => true,
    getBootProgress: async () => ({ error: null, fakeMode: false, message: 'Connecting to Ares', phase: 'browser', progress: 0, running: false, timestamp: Date.now() }),
    getBootstrapState: async () => ({ active: false, completedAt: Date.now(), error: null, log: [], manifest: null, setupChoice: null, stages: {}, startedAt: null, unsupportedPlatform: null }),
    onBootProgress: on,
    onBackendExit: on,
    onBootstrapEvent: on,
    onPreviewFileChanged: on,
    getPathForFile: () => '',
    sanitizeWorkspaceCwd: async (cwd) => ({ cwd: cwd || '', sanitized: false }),
    openExternal: async (raw) => {
      const url = new URL(raw)
      if (url.protocol !== 'https:' && url.protocol !== 'http:') throw new Error('Only web links can open in the browser.')
      window.open(url.href, '_blank', 'noopener,noreferrer')
    },
    writeClipboard: async (text) => { await navigator.clipboard.writeText(text); return true },
    quickEntry: {
      getSettings: async () => ({ enabled: false, error: null, registered: false, shortcut: '' }),
      setSettings: async () => { throw new Error('OS shortcuts require Desktop.') },
      submit: () => undefined,
      dismiss: () => undefined,
      pushState: () => undefined,
      onState: on,
      onSubmit: on,
      onShown: on
    },
    glassSupported: false,
    translucencySupported: false
  }
  Object.defineProperty(window, 'hermesDesktop', { value: bridge, configurable: true })
}
