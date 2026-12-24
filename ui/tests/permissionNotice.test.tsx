/**
 * The page says what a permission waiting for approval turns off, and stops saying it once
 * the app's own row reads approved.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, screen, waitFor } from '@testing-library/react'

import AutoImprovementPage from '../src/AutoImprovementPage'
import { i18nT } from '../src/i18n'
import { renderWithProviders } from './helpers'
import { stubNavigate } from './stubs/app-sdk'

const RUNS = i18nT('autoImprovement.runsWaiting')
const PULLS = i18nT('autoImprovement.pullRequestsWaiting')
const WAITS = { approved: false, staged: true }
const APPROVED = { approved: true, staged: false }

/** Mount the page over an app row a test can change; every other read answers `{}`. */
function mount(row: { current: unknown; status?: number }) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => (
    String(input) === '/api/apps/auto-improvement'
      ? new Response(JSON.stringify(row.current), { status: row.status ?? 200 })
      : new Response('{}')
  )))
  return renderWithProviders(<AutoImprovementPage />)
}

afterEach(() => vi.unstubAllGlobals())

describe('the notices for permissions that wait', () => {
  it('shows one notice per waiting permission, and each opens the page that approves it', async () => {
    mount({ current: { unattendedGrant: WAITS, pullRequestsGrant: WAITS } })
    expect(await screen.findByText(RUNS)).toBeInTheDocument()
    expect(screen.getByText(PULLS)).toBeInTheDocument()
    const buttons = screen.getAllByRole('button', { name: i18nT('autoImprovement.permissionReview') })
    expect(buttons).toHaveLength(2)
    for (const button of buttons) fireEvent.click(button)
    expect(stubNavigate.mock.calls).toEqual([
      ['/apps/detail/auto-improvement'],
      ['/apps/detail/auto-improvement'],
    ])
  })

  it('names only the permission that waits', async () => {
    mount({ current: { unattendedGrant: APPROVED, pullRequestsGrant: WAITS } })
    expect(await screen.findByText(PULLS)).toBeInTheDocument()
    expect(screen.queryByText(RUNS)).toBeNull()
  })

  it('drops the notice once the row reads approved', async () => {
    const row = { current: { unattendedGrant: WAITS } as unknown }
    const { queryClient } = mount(row)
    expect(await screen.findByText(RUNS)).toBeInTheDocument()
    row.current = { unattendedGrant: APPROVED }
    await act(() => queryClient.refetchQueries({ queryKey: ['auto-improvement-permissions'] }))
    await waitFor(() => expect(screen.queryByText(RUNS)).toBeNull())
  })

  it('claims nothing when the row cannot be read', async () => {
    const { queryClient } = mount({ current: { error: 'no' }, status: 500 })
    await waitFor(() => expect(queryClient.getQueryState(['auto-improvement-permissions'])?.status).toBe('error'))
    expect(screen.queryByText(RUNS)).toBeNull()
    expect(screen.queryByText(PULLS)).toBeNull()
  })
})
