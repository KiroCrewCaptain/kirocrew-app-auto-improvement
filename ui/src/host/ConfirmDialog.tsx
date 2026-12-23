/**
 * The page's async confirmation, restated from the dashboard's
 * `components/ConfirmDialog.tsx` over the SDK's `Modal` and `Btn`: `confirm(opts)`
 * resolves `true` only when the confirm button is pressed; Cancel, Escape, the X
 * button and a backdrop click resolve `false`. A second ask while one is open
 * answers the first "no", and an unmount answers "no". The dashboard's guide
 * marker on the confirm button is not an App Kit seam and is left off.
 */

import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { Btn, Modal } from '@kirocrew/app-sdk/ui'
import { i18nT } from '../i18n'

interface ConfirmOptions {
  title: string
  body: string
  confirmLabel: string
}

interface PendingConfirm {
  opts: ConfirmOptions
  resolve: (confirmed: boolean) => void
}

export function useConfirm(): {
  confirm: (opts: ConfirmOptions) => Promise<boolean>
  confirmDialog: ReactNode
} {
  const [pending, setPending] = useState<PendingConfirm | null>(null)
  const pendingRef = useRef<PendingConfirm | null>(null)
  const lastOptsRef = useRef<ConfirmOptions | null>(null)

  const confirm = useCallback((opts: ConfirmOptions) => {
    return new Promise<boolean>(resolve => {
      pendingRef.current?.resolve(false)
      const next = { opts, resolve }
      pendingRef.current = next
      lastOptsRef.current = opts
      setPending(next)
    })
  }, [])

  const settle = useCallback((confirmed: boolean) => {
    pendingRef.current?.resolve(confirmed)
    pendingRef.current = null
    setPending(null)
  }, [])

  useEffect(() => () => {
    pendingRef.current?.resolve(false)
    pendingRef.current = null
  }, [])

  const opts = pending?.opts ?? lastOptsRef.current
  const confirmDialog = opts ? (
    <Modal
      open={!!pending}
      onClose={() => settle(false)}
      title={opts.title}
      maxWidth={440}
      footer={
        <>
          <Btn onClick={() => settle(false)}>{i18nT('components.confirmDialog.cancel')}</Btn>
          <Btn danger onClick={() => settle(true)}>{opts.confirmLabel}</Btn>
        </>
      }
    >
      <p className="text-sm text-text break-words m-0">{opts.body}</p>
    </Modal>
  ) : null

  return { confirm, confirmDialog }
}
