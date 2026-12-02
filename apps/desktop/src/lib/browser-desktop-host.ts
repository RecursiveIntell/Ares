import type { HermesApiRequest, HermesConnection } from '@/global'

type Desktop = Window['hermesDesktop']

const TEXT_PREVIEW_MAX = 512 * 1024
const MEDIA_PREVIEW_MAX = 12 * 1024 * 1024
const DOWNLOAD_MAX = 100 * 1024 * 1024

function hostFilePath(path: string): string {
  if (!path.toLowerCase().startsWith('file:')) {
    return path
  }

  const url = new URL(path)

  if (url.hostname && url.hostname !== 'localhost') {
    throw new Error('File links must refer to the Ares host.')
  }

  const name = decodeURIComponent(url.pathname)

  return name.replace(/^\/([a-z]:\/)/i, '$1')
}

function dataUrl(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(new Error('Could not read the host file preview.'))
    reader.readAsDataURL(blob)
  })
}

declare global {
  interface Window {
    __HERMES_AUTH_REQUIRED__?: boolean
    __HERMES_BASE_PATH__?: string
    __HERMES_SESSION_TOKEN__?: string
  }
}

export function installBrowserDesktopHost() {
  // Electron preload stays authoritative.
  if (window.hermesDesktop) {
    return
  }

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
    if (connection && connection !== 'local') {
      throw new Error('Other gateways are not wired in this preview.')
    }
  }

  const fetchApi = async (request: HermesApiRequest): Promise<Response> => {
    requireLocalConnection(request.connectionId)
    const url = new URL(request.path, location.origin)

    if (url.origin !== location.origin || !url.pathname.startsWith('/api/') || url.hash) {
      throw new Error('Desktop browser requests must target this Ares gateway API.')
    }

    if (request.profile && !url.searchParams.has('profile')) {
      url.searchParams.set('profile', request.profile)
    }

    const headers = new Headers()

    if (!gated) {
      headers.set('X-Hermes-Session-Token', token)
    }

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

    if (!response.ok) {
      throw new Error(`Ares gateway request failed (HTTP ${response.status})`)
    }

    return response
  }

  const api = async <T>(request: HermesApiRequest): Promise<T> => (await fetchApi(request)).json() as Promise<T>

  const managedPath = (route: string, path: string) =>
    `/api/files${route}?path=${encodeURIComponent(hostFilePath(path))}`

  const readHostFile = async (path: string, max: number): Promise<Blob> => {
    const response = await fetchApi({ path: managedPath('/download', path) })
    const bytes = response.headers.get('Content-Length')

    if (!bytes || !/^\d+$/.test(bytes) || Number(bytes) > max) {
      await response.body?.cancel().catch(() => undefined)
      throw new Error('Host file is too large for this browser operation or has no known size.')
    }

    return response.blob()
  }

  const downloadHostFile = async (raw: string) => {
    const file = hostFilePath(raw)
    const content = await readHostFile(file, DOWNLOAD_MAX)
    // Never navigate to host file content as a same-origin document.
    const href = URL.createObjectURL(new Blob([content], { type: 'application/octet-stream' }))
    const link = document.createElement('a')
    link.href = href
    link.download = file.split(/[\\/]/).pop() || 'ares-artifact'
    document.body.append(link)

    try {
      link.click()
    } finally {
      link.remove()
      window.setTimeout(() => URL.revokeObjectURL(href), 60_000)
    }
  }

  const getGatewayWsUrl = async () => {
    const ws = new URL('/api/ws', location.origin)
    ws.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'

    if (gated) {
      const { ticket } = await api<{ ticket?: string }>({ path: '/api/auth/ws-ticket', method: 'POST' })

      if (!ticket) {
        throw new Error('Ares did not authorize a browser gateway connection.')
      }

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
    getProfileRoutes: async profiles =>
      profiles.map(profile => ({
        connectionId: 'local',
        mode: 'local',
        profile,
        targetProfile: profile
      })),
    revalidateConnection: async () => ({ ok: true, rebuilt: false }),
    touchBackend: async () => ({ ok: true }),
    claimAmbientCue: async () => true,
    getBootProgress: async () => ({
      error: null,
      fakeMode: false,
      message: 'Connecting to Ares',
      phase: 'browser',
      progress: 0,
      running: false,
      timestamp: Date.now()
    }),
    getBootstrapState: async () => ({
      active: false,
      completedAt: Date.now(),
      error: null,
      log: [],
      manifest: null,
      setupChoice: null,
      stages: {},
      startedAt: null,
      unsupportedPlatform: null
    }),
    onBootProgress: on,
    onBackendExit: on,
    onBootstrapEvent: on,
    onPreviewFileChanged: on,
    getPathForFile: () => '',
    sanitizeWorkspaceCwd: async cwd => ({ cwd: cwd || '', sanitized: false }),
    readDir: async path => {
      const { entries } = await api<{ entries: Array<{ name: string; path: string; is_directory: boolean }> }>({
        path: managedPath('', path)
      })

      return { entries: entries.map(({ name, path, is_directory }) => ({ name, path, isDirectory: is_directory })) }
    },
    readFileDataUrl: async path => dataUrl(await readHostFile(path, MEDIA_PREVIEW_MAX)),
    readFileText: async path => {
      const blob = await readHostFile(path, TEXT_PREVIEW_MAX)
      const text = await blob.text()

      return {
        text,
        binary: text.includes('\0'),
        byteSize: blob.size,
        mimeType: blob.type,
        path: hostFilePath(path),
        truncated: false
      }
    },
    openExternal: async raw => {
      if (/^file:/i.test(raw)) {
        await downloadHostFile(raw)

        return
      }

      const url = new URL(raw)

      if (url.protocol !== 'https:' && url.protocol !== 'http:') {
        throw new Error('Only web links can open in the browser.')
      }

      window.open(url.href, '_blank', 'noopener,noreferrer')
    },
    writeClipboard: async text => {
      await navigator.clipboard.writeText(text)

      return true
    },
    quickEntry: {
      getSettings: async () => ({ enabled: false, error: null, registered: false, shortcut: '' }),
      setSettings: async () => {
        throw new Error('OS shortcuts require Desktop.')
      },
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
