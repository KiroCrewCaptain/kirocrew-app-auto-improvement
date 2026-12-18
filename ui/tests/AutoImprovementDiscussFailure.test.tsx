/**
 * A Discuss button whose chat could not be started says why.
 *
 * `useAgentSession` records the failure in its `error`; the page used to read only
 * `openSession` and `busy`, so a refused folder or slot create, or a declined first turn,
 * left the person with a click that did nothing. These tests drive the real hook with the
 * chat host calls faked, and read what the page shows.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

const chat = vi.hoisted(() => ({
  listChatFolders: vi.fn(),
  createChatFolder: vi.fn(),
  createSlot: vi.fn(),
  deleteSlot: vi.fn(),
  probeSlotExists: vi.fn(),
  slotDetail: vi.fn(),
  sendSeed: vi.fn(),
}))

vi.mock('../src/host/chat', async (importOriginal) => {
  const real = await importOriginal<typeof import('../src/host/chat')>()
  return { ...real, ...chat }
})

import AutoImprovementPage from '../src/AutoImprovementPage'
import { sessionOpenTiming } from '../src/lib/agentSession'
import { stubOpenChat } from './stubs/app-sdk'

const FINDINGS = [
  { fp: 'f1', kind: 'bug', target: 'src/cache.py::get', status: 'filed', pr: 'https://github.com/zzq/fabric/pull/9' },
  { fp: 'f2', kind: 'perf', target: 'src/index.py::scan', status: 'filed' },
]

const SETTLE_MS = sessionOpenTiming.newSessionSettleMs

function respond(url: string, init?: RequestInit) {
  const json = (body: unknown) => ({ ok: true, status: 200, json: async () => body })
  if (init?.method === 'PUT') return json({ session: { slot_key: 'slot-1', status: 'open' } })
  if (url.includes('/sessions/')) return json({ session: null })
  if (url.includes('/pr-status')) {
    return json({ ok: true, url: 'https://github.com/zzq/fabric/pull/9', number: 9, title: 'Tune the cache', verdict: 'READY' })
  }
  if (url.includes('/findings')) return json({ findings: FINDINGS })
  if (url.includes('/ruler')) return json({ status: 'calibrated', primary: { label: 'p95 latency' } })
  if (url.includes('/settings')) {
    return json({ target_display: 'zzq/fabric', target_url: 'https://github.com/zzq/fabric', branch: 'origin/main' })
  }
  return json({})
}

function mountPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <AutoImprovementPage />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  vi.resetAllMocks()
  sessionOpenTiming.newSessionSettleMs = 0
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => respond(String(input), init)))
  chat.listChatFolders.mockResolvedValue([{ id: 'f1', name: 'Auto-Improve - zzq/fabric', parent_id: '' }])
  chat.createSlot.mockResolvedValue({ key: 'slot-1', folder_id: 'f1' })
  chat.deleteSlot.mockResolvedValue(undefined)
  chat.sendSeed.mockResolvedValue({ status: 'dispatched', body: {} })
})

afterEach(() => {
  vi.unstubAllGlobals()
  sessionOpenTiming.newSessionSettleMs = SETTLE_MS
})

describe('Discuss buttons report a chat that could not be started', () => {
  it('shows the reason when the ruler discussion cannot create its slot', async () => {
    chat.createSlot.mockRejectedValue(new Error('chat is unavailable right now'))
    mountPage()
    // The folder name comes from /settings and the button from /ruler: wait for both.
    await screen.findByText('zzq/fabric')
    await screen.findByText(/p95 latency/)
    fireEvent.click(screen.getByRole('button', { name: 'Discuss the ruler' }))
    expect(await screen.findByText(/chat is unavailable right now/)).toBeTruthy()
    // The notice names the action that failed, not only the host's raw reason.
    expect(screen.getByText('Could not start a new session')).toBeTruthy()
  })

  it('shows the reason beside a pull request whose discussion cannot start', async () => {
    chat.listChatFolders.mockRejectedValue(new Error('folder list refused'))
    mountPage()
    const discuss = await screen.findByRole('button', { name: 'Discuss this pull request' }, { timeout: 5000 })
    fireEvent.click(discuss)
    expect(await screen.findByText(/folder list refused/)).toBeTruthy()
  })

  it('shows the reason under the finding whose discussion cannot create its slot', async () => {
    chat.createSlot.mockRejectedValue(new Error('slot create refused'))
    mountPage()
    // The folder name comes from /settings: wait for it before pressing.
    await screen.findByText('zzq/fabric')
    const buttons = await screen.findAllByRole('button', { name: 'Discuss this finding' })
    expect(buttons).toHaveLength(FINDINGS.length)
    const pressed = buttons[buttons.length - 1]
    fireEvent.click(pressed)
    const row = pressed.closest('li') as HTMLElement
    expect(await within(row).findByText(/slot create refused/)).toBeTruthy()
    // Only the pressed row and nowhere else: not the other finding, not the ruler card.
    expect(screen.getAllByRole('alert')).toHaveLength(1)
  })

  it('shows each failure beside its own button when two opens overlap', async () => {
    let rejectRuler: (e: Error) => void = () => {}
    chat.createSlot
      .mockImplementationOnce(() => new Promise((_, reject) => { rejectRuler = reject }))
      .mockRejectedValueOnce(new Error('slot create refused'))
    mountPage()
    await screen.findByText('zzq/fabric')
    await screen.findByText(/p95 latency/)
    fireEvent.click(screen.getByRole('button', { name: 'Discuss the ruler' }))
    await waitFor(() => expect(chat.createSlot).toHaveBeenCalledTimes(1))
    const finding = (await screen.findAllByRole('button', { name: 'Discuss this finding' }))[0]
    fireEvent.click(finding)
    const row = finding.closest('li') as HTMLElement
    await within(row).findByText(/slot create refused/)
    rejectRuler(new Error('ruler chat refused'))
    const rulerReason = await screen.findByText(/ruler chat refused/)
    // The ruler's failure lands in the ruler card, never under the finding row.
    expect(rulerReason.closest('li')).toBeNull()
    expect(within(row).queryByRole('alert')).toBeNull()
  })

  it('still shows the reason when the repository loads while the open is pending', async () => {
    let releaseConfig: () => void = () => {}
    const configHeld = new Promise<void>((resolve) => { releaseConfig = resolve })
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes('/settings')) await configHeld
      return respond(String(input), init)
    }))
    // Before /settings answers, the page names the repository 'repository'.
    chat.listChatFolders.mockResolvedValue([{ id: 'f0', name: 'Auto-Improve - repository', parent_id: '' }])
    let rejectRuler: (e: Error) => void = () => {}
    chat.createSlot.mockImplementationOnce(() => new Promise((_, reject) => { rejectRuler = reject }))
    mountPage()
    await screen.findByText(/p95 latency/)
    fireEvent.click(screen.getByRole('button', { name: 'Discuss the ruler' }))
    await waitFor(() => expect(chat.createSlot).toHaveBeenCalledTimes(1))
    releaseConfig()
    await screen.findByText('zzq/fabric')
    rejectRuler(new Error('chat is unavailable right now'))
    expect(await screen.findByText(/chat is unavailable right now/)).toBeTruthy()
  })

  it('shows the reason when the host declines the first turn', async () => {
    chat.sendSeed.mockResolvedValue({ status: 'refused', reason: 'host is busy' })
    mountPage()
    // The folder name comes from /settings and the button from /ruler: wait for both.
    await screen.findByText('zzq/fabric')
    await screen.findByText(/p95 latency/)
    fireEvent.click(screen.getByRole('button', { name: 'Discuss the ruler' }))
    expect(await screen.findByText(/host is busy/)).toBeTruthy()
    // The refused turn's message already opens with the failed action, so it is said once.
    expect(screen.getAllByText(/Could not start a new session/)).toHaveLength(1)
    expect(chat.deleteSlot).toHaveBeenCalledWith('slot-1')
  })

  it('clears the reason when a later try starts the chat', async () => {
    chat.createSlot.mockRejectedValueOnce(new Error('chat is unavailable right now'))
    mountPage()
    // The folder name comes from /settings and the button from /ruler: wait for both.
    await screen.findByText('zzq/fabric')
    await screen.findByText(/p95 latency/)
    const discuss = screen.getByRole('button', { name: 'Discuss the ruler' })
    fireEvent.click(discuss)
    await screen.findByText(/chat is unavailable right now/)
    fireEvent.click(discuss)
    await waitFor(() => expect(stubOpenChat).toHaveBeenCalledWith({ slotKey: 'slot-1' }))
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('lets a person dismiss the notice, in the pull request row and on the ruler', async () => {
    chat.listChatFolders.mockRejectedValue(new Error('folder list refused'))
    mountPage()
    await screen.findByText('zzq/fabric')
    const prDiscuss = await screen.findByRole('button', { name: 'Discuss this pull request' }, { timeout: 5000 })
    fireEvent.click(prDiscuss)
    const row = prDiscuss.closest('tr') as HTMLElement
    await within(row).findByText(/folder list refused/)
    fireEvent.click(within(row).getByRole('button', { name: 'Dismiss' }))
    await waitFor(() => expect(within(row).queryByText(/folder list refused/)).toBeNull())

    await screen.findByText(/p95 latency/)
    fireEvent.click(screen.getByRole('button', { name: 'Discuss the ruler' }))
    await screen.findByText(/folder list refused/)
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }))
    await waitFor(() => expect(screen.queryByText(/folder list refused/)).toBeNull())
  })

  it('shows nothing when the chat starts', async () => {
    mountPage()
    // The folder name comes from /settings and the button from /ruler: wait for both.
    await screen.findByText('zzq/fabric')
    await screen.findByText(/p95 latency/)
    fireEvent.click(screen.getByRole('button', { name: 'Discuss the ruler' }))
    await waitFor(() => expect(stubOpenChat).toHaveBeenCalledWith({ slotKey: 'slot-1' }))
    expect(screen.queryByRole('alert')).toBeNull()
  })
})
