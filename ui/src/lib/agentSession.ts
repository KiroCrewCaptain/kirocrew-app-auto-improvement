// Resumable chat sessions for auto-improvement subjects (pull requests,
// findings, the ruler, a run).
//
// The app this was ported from had exactly ONE chat affordance:
// `useChatLauncher().openChat({message})`, which always started a brand-new
// session and returned nothing. Clicking "Discuss this CR" twice gave you two
// unrelated conversations and no way back to the first, so context was lost
// every time.
//
// Here each subject gets a DURABLE session link: the slot key is persisted by
// the app backend (PUT /api/apps/auto-improvement/sessions/<key>), so a repeat
// click RESUMES the same conversation. Sessions are filed into one chat folder
// per repository, which keeps a night's run from scattering loose sessions
// through the sidebar.
//
// Through the App Kit only: the chat slot, folder and send endpoints are reached
// through the host's permission-scoped client (`./host/chat`), and the session is
// opened with `useChatLauncher().openChat({slotKey})`. The built-in dispatched the
// dashboard's own Redux thunks and imported its `api` client, which an installed
// bundle cannot reach; PORTING.md maps each one.
import { useCallback, useRef, useState } from 'react'
import { useChatLauncher } from '@kirocrew/app-sdk'

import { API, getJson, sendJson } from '../api'
import {
  createChatFolder,
  createSlot,
  deleteSlot,
  isMissingSlotError,
  listChatFolders,
  probeSlotExists,
  sendSeed,
} from '../host/chat'
import { ensureChatFolder } from '../host/ensureChatFolder'
import { settleSeedReceipt } from '../host/seedReceipt'
import { hostSdkLevel } from '../hostSdk'

/**
 * How long a NEW session waits before the chat launcher opens it, on an older host.
 *
 * The launcher (`useChatLauncher().openChat({slotKey})`) opens `/chat?sid=<key>`.
 * From App Kit level 2 the host's chat page waits (bounded) for its session list to
 * show a slot the app just created before it opens it, so the app opens at once
 * there. An older host keeps that `sid` only when its list already holds the slot,
 * and a slot this app created moments earlier reaches the list through the gateway's
 * create broadcast: measured on a capture gateway, an immediate open dropped the
 * `sid` and stayed on the previously active chat, while the same open 1.5 s later
 * landed on the new session. So below level 2 this is a bounded wait, not a barrier.
 * A resumed session is already in the list and opens at once. Mutable only so the
 * tests can set it to 0.
 */
export const sessionOpenTiming = { newSessionSettleMs: 1500 }

/** The App Kit level whose chat launcher waits for a just-created session itself. */
const LAUNCHER_AWAITS_NEW_SESSION_LEVEL = 2

/** One folder per target repository groups every session from its runs. */
const FOLDER_PREFIX = 'Auto-Improve - '
/** Keep slot titles short enough to read in the folder's session list. */
const TITLE_MAX = 48

/** The kinds of thing a session can be about. Part of the record key, so two
 *  subjects of different kinds can share a number without colliding. */
export type SubjectKind = 'pr' | 'finding' | 'ruler' | 'run'

export interface SessionRecord {
  key: string
  slot_key?: string
  folder_id?: string
  status?: string
  subject?: string
  title?: string
  url?: string
}

export function truncate(s: string, max: number = TITLE_MAX): string {
  if (s.length <= max) return s
  let head = s.slice(0, max)
  // A cut through an emoji would leave half of its surrogate pair.
  if (/[\ud800-\udbff]$/.test(head)) head = head.slice(0, -1)
  return head.trimEnd() + '…'
}

/** Strip a component down to something safe to put in a filename.
 *
 *  Path syntax is stripped rather than escaped: a run of dots collapses away
 *  entirely instead of surviving as `..-..-`, which is what a naive
 *  character-class filter leaves behind. */
function safeSegment(raw: string, fallback: string): string {
  const safe = raw
    // Drop path separators and dot-runs first: '../../etc' must not become
    // '..-..-etc'. A single dot inside a token (a version, a hash) is kept.
    .replace(/\.{2,}/g, '')
    .replace(/[/\\]+/g, '-')
    .replace(/[^A-Za-z0-9._-]+/g, '-')
    // Leading dots/dashes are meaningless here and a leading dot hides a file.
    .replace(/^[.\-]+|[.\-]+$/g, '')
  return safe || fallback
}

/** A deterministic 8-hex-char fingerprint of a raw string.
 *
 *  `safeSegment` is LOSSY on purpose (it drops path syntax), so two distinct raw
 *  values can collapse to the same safe segment — `team/service-api` and
 *  `team-service/api` both become `team-service-api`. When that segment is a chat
 *  session key, the collision RESUMES the wrong repository's conversation. Appending
 *  this fingerprint of the RAW value makes the mapping injective again while keeping
 *  the readable prefix and staying inside the `[A-Za-z0-9._-]` charset the backend
 *  re-validates. FNV-1a, 32-bit prime (`Math.imul` truncates operands to 32-bit, so
 *  the 64-bit prime would silently collapse — same caveat as `lib/widgetSlug.ts`);
 *  no crypto properties needed, only collision resistance for distinct inputs. */
function fingerprint(raw: string): string {
  let h = 0x811c9dc5 >>> 0
  for (let i = 0; i < raw.length; i++) {
    h = Math.imul(h ^ raw.charCodeAt(i), 0x01000193) >>> 0
  }
  const HEX = '0123456789abcdef'
  let out = ''
  for (let shift = 28; shift >= 0; shift -= 4) out += HEX[(h >> shift) & 0xf]
  return out
}

/** A filename-safe, INJECTIVE encoding of a component: the readable safe segment
 *  plus a fingerprint of the RAW input, so distinct raw values never share a key
 *  even when their safe segments collide. */
function keySegment(raw: string, fallback: string): string {
  return `${safeSegment(raw, fallback)}.${fingerprint(raw)}`
}

/** Stable record key for a subject. Kind-namespaced so `finding/7` and `pr/7`
 *  are different conversations, and REPO-namespaced so two repositories do not
 *  share one.
 *
 *  The repo segment is not decoration. Session records live at the data ROOT, not
 *  under the per-repository workspace (`store.sessions_dir`: "a chat session ...
 *  may reference any repo, so it is not scoped to the active one"), so that root is
 *  shared by every target the app is ever pointed at. Without the repo, discussing
 *  repo A's PR #1 and then repo B's PR #1 resumes A's conversation about a
 *  different pull request — and `ruler`/`run` subjects, whose ids are constants like
 *  `current`, collided for EVERY repository at once.
 *
 *  The key becomes a filename on the backend, which validates it again and rejects
 *  anything unsafe — this is the first of two gates, not the only one. */
export function sessionKey(kind: SubjectKind, id: string | number, repo: string): string {
  // `keySegment` (not `safeSegment`): the safe form is lossy, so `team/service-api`
  // and `team-service/api` would otherwise produce the same key and cross-resume each
  // other's chat. The fingerprint of the raw value keeps distinct repos/ids distinct.
  return `${kind}-${keySegment(repo, 'norepo')}-${keySegment(String(id), 'unknown')}`
}

async function loadRecord(key: string): Promise<SessionRecord | null> {
  try {
    const body = await getJson<{ session?: SessionRecord | null }>(`${API}/sessions/${encodeURIComponent(key)}`)
    return body.session ?? null
  } catch {
    return null
  }
}

async function saveRecord(key: string, patch: Partial<SessionRecord>): Promise<SessionRecord | null> {
  try {
    const body = await sendJson<{ session?: SessionRecord | null }>(
      'PUT',
      `${API}/sessions/${encodeURIComponent(key)}`,
      patch,
    )
    return body.session ?? null
  } catch {
    return null
  }
}

/** Resolve the "Auto-Improve - <repo>" folder id, creating it on first use.
 *  Matched by name because folders have no upsert endpoint. A rejected list or
 *  create propagates untouched; a create that answers without an id throws, so the
 *  `Promise<string>` contract holds without a silent `undefined` folder id. */
async function resolveFolderId(repo: string): Promise<string> {
  const id = await ensureChatFolder({
    list: () => listChatFolders(),
    create: (name) => createChatFolder(name),
    name: `${FOLDER_PREFIX}${repo}`,
  })
  if (!id) throw new Error('Chat folder create returned no id')
  return id
}

// Whether a rejection means the slot is genuinely GONE (and so justifies opening
// a replacement) is decided by `isMissingSlotError` (`host/chat.ts`, the
// dashboard's `utils/thunkError` rule): the status a refusal carries, never its
// prose when a status is there.

export interface OpenSessionArgs {
  kind: SubjectKind
  /** Subject id — a PR number, a finding fingerprint, a run id. */
  id: string | number
  /** Repository slug ("owner/name") used for the folder. */
  repo: string
  /** Slot title, already formatted (e.g. "PR #42 · Speed up the parser"). */
  title: string
  /** The fully-built seed prompt for the first turn. */
  prompt: string
  /** Optional subject URL, stored on the record for link-out. */
  url?: string
}

export interface UseAgentSession {
  /** Open or resume the session, then open it in /chat. Returns the record, or
   *  null if it could not be started. */
  openSession: (args: OpenSessionArgs) => Promise<SessionRecord | null>
  busy: boolean
  error: Error | null
  /** The subject of the open that `error` came from, so a page whose buttons share
   *  this hook shows the reason beside the button that failed. Kind and id only:
   *  the repository can change under a pending open when the config loads. */
  errorFor: { kind: SubjectKind; id: string | number } | null
  /** Clears `error` and `errorFor`, for a notice the person dismisses. */
  dismissError: () => void
}

export function useAgentSession(): UseAgentSession {
  const { openChat } = useChatLauncher()
  const [busy, setBusy] = useState(false)
  const [failure, setFailure] = useState<{
    error: Error
    subject: { kind: SubjectKind; id: string | number }
  } | null>(null)
  // SYNCHRONOUS re-entry latch, keyed by session. `setBusy(true)` cannot serve as one:
  // React state is applied asynchronously, so a rapid double-click runs `openSession`
  // twice before either render lands — both see "no record", both create a seeded slot,
  // and the second `saveRecord` overwrites the first slot mapping, orphaning a live
  // conversation. A ref mutates immediately, which is what closes the window. Keyed
  // rather than a single boolean so opening two DIFFERENT subjects stays parallel.
  // Raised by the GPT review.
  const inFlight = useRef<Set<string>>(new Set())

  const openSession = useCallback(
    async ({ kind, id, repo, title, prompt, url }: OpenSessionArgs): Promise<SessionRecord | null> => {
      const key = sessionKey(kind, id, repo)
      if (inFlight.current.has(key)) return null
      inFlight.current.add(key)
      setBusy(true)
      setFailure(null)
      // Set once a slot exists but is not yet linked to a record; cleared as soon
      // as the seed is in flight. See the rollback in the catch below.
      let createdSlotKey: string | null = null
      try {
        // Resume: reattach to a still-live session. The slot's detail is read
        // first, so a deleted slot 404s and we fall through to a fresh one.
        const existing = await loadRecord(key)
        if (existing?.slot_key) {
          let resumed = false
          try {
            await probeSlotExists(existing.slot_key)
            resumed = true
          } catch (e) {
            if (!isMissingSlotError(e)) throw e
          }
          if (resumed) {
            openChat({ slotKey: existing.slot_key })
            return existing
          }
        }

        // Fresh session: folder -> slot (filed + titled) -> seed and run -> link.
        const folderId = await resolveFolderId(repo)
        // Title on the CREATE payload, not a rename afterwards. `createSlot`
        // accepts it for the reason its own comment gives: the server pins the
        // name (locking the background auto-titler out) and the create broadcast
        // already carries it. A follow-up rename instead paints a generated title
        // first and, being best-effort, can fail silently -- leaving the slot with
        // whatever the auto-titler chooses. Same shape the Issue Radar path uses.
        // App-owned workstreams choose their memory contract explicitly; a
        // general chat preference must not silently alter their behavior.
        const slot = await createSlot({
          folder_id: folderId,
          title: truncate(title),
          memory_mode: 'persistent',
          no_session_folder: true,
        })
        // The slot is persisted but not yet linked, so a failure before the seed
        // would leave an empty session that the next click cannot find. Rollback
        // covers exactly that window and stops the moment the seed is in flight:
        // once the POST may have been accepted the agent is starting, and
        // deleting the slot would cancel real work over a metadata hiccup.
        createdSlotKey = slot.key
        // The send transport owns the receipt contract (`POST /api/chat?ws=1`
        // RESOLVES on 4xx/5xx, a 200 can still decline with `{ok:false}`, a hung
        // POST is bounded by its deadline) and never rejects: every outcome is
        // a receipt status.
        const seedInFlight = sendSeed(prompt, slot.key)
        createdSlotKey = null
        const receipt = await seedInFlight
        // `settleSeedReceipt` owns the seed policy (shared with the other app
        // seeder): only a seed that provably never ran -- refused, or no receipt
        // and the slot stays empty -- tears the empty slot down; recording and
        // navigating to it would be exactly the empty session this guard exists
        // to prevent. Everything else is, or may be, running and is recorded.
        const verdict = await settleSeedReceipt(receipt, slot.key)
        if (!verdict.ran) {
          await deleteSlot(slot.key).catch(() => {})
          throw new Error(verdict.reason)
        }
        const record = await saveRecord(key, {
          slot_key: slot.key,
          folder_id: folderId,
          status: 'open',
          subject: String(id),
          title,
          url,
        })
        // The launcher opens /chat on this slot. The built-in also asked the sidebar
        // to expand the app's folder (`requestSlotFolderOpen`); the App Kit has no
        // such call, so a collapsed folder stays collapsed (PORTING.md, UI gaps).
        if (
          hostSdkLevel() < LAUNCHER_AWAITS_NEW_SESSION_LEVEL &&
          sessionOpenTiming.newSessionSettleMs > 0
        ) {
          await new Promise((resolve) => setTimeout(resolve, sessionOpenTiming.newSessionSettleMs))
        }
        openChat({ slotKey: slot.key })
        return record
      } catch (e) {
        // Only ever removes a slot whose first turn never started, so a retry
        // cannot stack up empty sessions and a running one is never destroyed.
        // The original failure is what matters, so a failed cleanup is swallowed.
        if (createdSlotKey) {
          await deleteSlot(createdSlotKey).catch(() => {})
        }
        setFailure({ error: e as Error, subject: { kind, id } })
        return null
      } finally {
        // Release the latch on EVERY exit (resume, fresh, throw) or the subject can
        // never be opened again for the lifetime of the hook.
        inFlight.current.delete(key)
        setBusy(false)
      }
    },
    [openChat],
  )

  const dismissError = useCallback(() => setFailure(null), [])

  return {
    openSession,
    busy,
    error: failure?.error ?? null,
    errorFor: failure?.subject ?? null,
    dismissError,
  }
}
