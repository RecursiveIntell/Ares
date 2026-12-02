// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest'

import { installBrowserDesktopHost } from './browser-desktop-host'

afterEach(() => {
  Reflect.deleteProperty(window, 'hermesDesktop')
  Reflect.deleteProperty(window, '__HERMES_SESSION_TOKEN__')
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
  await expect(window.hermesDesktop.api({ path: 'https://other.invalid/api/sessions' })).rejects.toThrow(/this Ares gateway/)
  await expect(window.hermesDesktop.api({ path: '/api/sessions', connectionId: 'other' })).rejects.toThrow(/not wired/)
  await expect(window.hermesDesktop.api({ path: '/auth/browser-bootstrap' })).rejects.toThrow(/this Ares gateway/)
  expect(fetcher).not.toHaveBeenCalled()
  await expect(window.hermesDesktop.api({ path: '/api/profiles/sessions?profile=all', profile: 'sandbox' })).resolves.toEqual({ ok: true })
  const [url, options] = fetcher.mock.calls[0]
  expect(url.origin).toBe(location.origin)
  expect(url.searchParams.get('profile')).toBe('all')
  expect(options.redirect).toBe('error')
  expect(new Headers(options.headers).get('X-Hermes-Session-Token')).toBe('unit-test-only')
  expect(window.hermesDesktop.productionPermit).toBeUndefined()
  expect(window.hermesDesktop.forgeApproval).toBeUndefined()
})
