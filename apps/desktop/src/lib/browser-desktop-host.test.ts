// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest'

import { installBrowserDesktopHost } from './browser-desktop-host'

afterEach(() => {
  Reflect.deleteProperty(window, 'hermesDesktop')
  Reflect.deleteProperty(window, '__HERMES_SESSION_TOKEN__')
  Reflect.deleteProperty(window, '__HERMES_AUTH_REQUIRED__')
  vi.unstubAllGlobals()
})

it('keeps an existing Electron preload authoritative', () => {
  const native = { api: vi.fn() }
  Object.defineProperty(window, 'hermesDesktop', { value: native, configurable: true })
  installBrowserDesktopHost()
  expect(window.hermesDesktop).toBe(native)
})

it('fails closed without a browser launch token', () => {
  expect(() => installBrowserDesktopHost()).toThrow(/authenticated/)
  expect(Reflect.has(window, 'hermesDesktop')).toBe(false)
})

it('only sends the launch token to the same Ares API and preserves explicit scope', async () => {
  window.__HERMES_SESSION_TOKEN__ = 'unit-test-only'
  const fetcher = vi.fn(async (_url: URL, _options: RequestInit) => Response.json({ ok: true }))
  vi.stubGlobal('fetch', fetcher)
  installBrowserDesktopHost()
  await expect(window.hermesDesktop.api({ path: 'https://other.invalid/api/sessions' })).rejects.toThrow(
    /this Ares gateway/
  )
  await expect(window.hermesDesktop.api({ path: '/api/sessions', connectionId: 'other' })).rejects.toThrow(/not wired/)
  await expect(window.hermesDesktop.api({ path: '/auth/browser-bootstrap' })).rejects.toThrow(/this Ares gateway/)
  expect(fetcher).not.toHaveBeenCalled()
  await expect(
    window.hermesDesktop.api({ path: '/api/profiles/sessions?profile=all', profile: 'sandbox' })
  ).resolves.toEqual({ ok: true })
  const [url, options] = fetcher.mock.calls[0]
  expect(url.origin).toBe(location.origin)
  expect(url.searchParams.get('profile')).toBe('all')
  expect(options.redirect).toBe('error')
  expect(new Headers(options.headers).get('X-Hermes-Session-Token')).toBe('unit-test-only')
  expect(window.hermesDesktop.productionPermit).toBeUndefined()
  expect(window.hermesDesktop.forgeApproval).toBeUndefined()
})

it('uses the signed-in browser session and asks for a new WebSocket ticket on every dial', async () => {
  window.__HERMES_AUTH_REQUIRED__ = true
  window.__HERMES_SESSION_TOKEN__ = 'must-not-use'
  let issued = 0
  const fetcher = vi.fn(async (_url: URL, _options: RequestInit) => Response.json({ ticket: `fixture-${++issued}` }))
  vi.stubGlobal('fetch', fetcher)
  installBrowserDesktopHost()
  const connection = await window.hermesDesktop.getConnection()
  expect(connection.token).toBe('')
  expect(connection.wsUrl).toBe('')
  expect(connection.authMode).toBe('oauth')
  const first = new URL((await window.hermesDesktop.getGatewayWsUrl!()) as string)
  const second = new URL((await window.hermesDesktop.getGatewayWsUrl!()) as string)
  expect(first.searchParams.get('ticket')).toBe('fixture-1')
  expect(second.searchParams.get('ticket')).toBe('fixture-2')
  expect(first.searchParams.has('token')).toBe(false)

  for (const [url, options] of fetcher.mock.calls) {
    expect(url.pathname).toBe('/api/auth/ws-ticket')
    expect(options.method).toBe('POST')
    expect(options.credentials).toBe('same-origin')
    expect(new Headers(options.headers).has('X-Hermes-Session-Token')).toBe(false)
  }

  fetcher.mockResolvedValueOnce(Response.json({}, { status: 401 }))
  await expect(window.hermesDesktop.getGatewayWsUrl!()).rejects.toThrow('HTTP 401')
})

it('uses only managed host-file endpoints for browsing and bounded previews', async () => {
  window.__HERMES_AUTH_REQUIRED__ = true

  const fetcher = vi.fn(async (_url: URL, _options: RequestInit) =>
    Response.json({ entries: [{ name: 'report.txt', path: '/workspace/report.txt', is_directory: false }] })
  )

  vi.stubGlobal('fetch', fetcher)
  installBrowserDesktopHost()
  await expect(window.hermesDesktop.readDir('/workspace')).resolves.toEqual({
    entries: [{ name: 'report.txt', path: '/workspace/report.txt', isDirectory: false }]
  })
  expect(fetcher.mock.calls[0][0].pathname).toBe('/api/files')
  expect(fetcher.mock.calls[0][0].searchParams.get('path')).toBe('/workspace')
  fetcher.mockResolvedValueOnce(
    new Response('host report', {
      headers: { 'Content-Type': 'text/plain', 'Content-Length': '11' }
    })
  )
  await expect(window.hermesDesktop.readFileText('file:///workspace/report.txt')).resolves.toMatchObject({
    text: 'host report',
    path: '/workspace/report.txt',
    binary: false
  })
  expect(fetcher.mock.calls[1][0].pathname).toBe('/api/files/download')
  expect(fetcher.mock.calls[1][1].credentials).toBe('same-origin')
  fetcher.mockResolvedValueOnce(new Response('', { headers: { 'Content-Length': '99999999' } }))
  await expect(window.hermesDesktop.readFileText('/workspace/too-large')).rejects.toThrow(/too large/)
  fetcher.mockResolvedValueOnce(new Response('', { status: 403 }))
  await expect(window.hermesDesktop.readFileDataUrl('/outside/root')).rejects.toThrow(/HTTP 403/)
  await expect(window.hermesDesktop.openExternal('file://other.invalid/data')).rejects.toThrow(/Ares host/)
})
