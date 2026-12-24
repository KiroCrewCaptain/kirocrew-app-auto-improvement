/**
 * A light stand-in for the host's `@kirocrew/app-sdk`, at App Kit level 1.
 *
 * Only the names the bundle uses, with the host's documented behaviour where a
 * test depends on it. The `stub*` / `resetStubSdk` exports are test controls; no
 * host module has them. A test that needs an older host replaces this module
 * with `vi.mock`.
 *
 * `useAppApi().raw` is a same-origin `fetch` that throws the host's scoped error
 * shape (`status` + raw `body`) on a non-2xx, so a test that stubs `fetch` drives
 * the page through the same transport the dashboard hands it.
 */

import { vi } from 'vitest'
import type { KeyboardEvent } from 'react'
import type { AppApi, ChatLaunchOptions, DateOptions, NumberOptions } from '@kirocrew/app-sdk'

let locale = 'en'

/** The host's active language for the next lookups. */
export function stubLocale(next: string): void {
  locale = next
}

export const stubOpenChat = vi.fn<(opts?: ChatLaunchOptions) => void>()

/** What `useNavigate()` hands the page; a test reads the paths it was asked for. */
export const stubNavigate = vi.fn<(path: string) => void>()

export function useNavigate(): (path: string) => void {
  return stubNavigate
}

export function resetStubSdk(): void {
  locale = 'en'
  stubOpenChat.mockReset()
  stubNavigate.mockReset()
}

export function activeLocale(): string {
  return locale
}

export function useLanguageGeneration(): number {
  return 0
}

export function fmtNumber(value: number, options?: NumberOptions): string {
  if (!Number.isFinite(value)) return '—'
  return new Intl.NumberFormat(locale, options).format(value)
}

export function fmtDateTime(value: Date | number | string, options?: DateOptions): string {
  return new Intl.DateTimeFormat(locale, { dateStyle: 'medium', timeStyle: 'short', ...options }).format(new Date(value))
}

export function compareText(a: string, b: string): number {
  return new Intl.Collator(locale, { numeric: true, sensitivity: 'base' }).compare(a, b)
}

// A live binding, so a test can model another host level (`setStubSdkLevel`).
export let APP_SDK_LEVEL = 1
export function setStubSdkLevel(level: number): void {
  APP_SDK_LEVEL = level
}

class ScopedError extends Error {
  status: number
  body: string
  constructor(status: number, body: string) {
    super(`API ${status}: ${body}`)
    this.name = 'AppApiError'
    this.status = status
    this.body = body
  }
}

async function bodyText(r: Response): Promise<string> {
  // A test's fetch double may answer with only `json()`; the host reads the text.
  if (typeof r.text === 'function') return r.text().catch(() => r.statusText)
  try {
    return JSON.stringify(await r.json())
  } catch {
    return ''
  }
}

async function raw(path: string, init?: RequestInit): Promise<Response> {
  const r = await fetch(path, { ...init })
  if (!r.ok) throw new ScopedError(r.status, await bodyText(r))
  return r
}

const unstubbed = () => Promise.reject(new Error('stub app-sdk: only raw() is used'))

const API: AppApi = { raw, request: unstubbed, get: unstubbed, post: unstubbed, put: unstubbed, del: unstubbed }

export function useAppApi(): AppApi {
  return API
}

export function useChatLauncher(): { openChat: (opts?: ChatLaunchOptions) => void } {
  return { openChat: stubOpenChat }
}

export function useImeGuard() {
  return {
    bindComposition: () => ({}),
    claimEnter: (e: KeyboardEvent<HTMLElement>) => {
      if (e.nativeEvent.isComposing) return false
      e.preventDefault()
      return true
    },
    bindEnter: ({ onEnter, onEscape, onBlur }: { onEnter?: () => void; onEscape?: () => void; onBlur?: () => void }) => ({
      onKeyDown: (e: KeyboardEvent<HTMLElement>) => {
        if (e.nativeEvent.isComposing) return
        if (e.key === 'Enter') {
          e.preventDefault()
          onEnter?.()
        } else if (e.key === 'Escape') {
          onEscape?.()
        }
      },
      onBlur: () => onBlur?.(),
    }),
  }
}
