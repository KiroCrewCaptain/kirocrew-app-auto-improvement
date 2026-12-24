// Which of the app's permissions wait for the owner, and the notice that says what is off.
//
// The gateway keeps a permission off until the owner approves it on the app's page. The
// app's own row (GET /api/apps/auto-improvement) says which one waits; reading it starts
// nothing. A row that cannot be read shows no notice.
import { useQuery, type QueryClient } from '@tanstack/react-query'

import { useNavigate } from '@kirocrew/app-sdk'
import { Btn } from '@kirocrew/app-sdk/ui'

import { API, getJson } from './api'
import { i18nT } from './i18n'

/** The dashboard page that shows the permission and its approve button. */
export const APPROVE_PATH = '/apps/detail/auto-improvement'

const ROW_KEY = ['auto-improvement-permissions']

interface AppRow {
  unattendedGrant?: { staged?: boolean }
  pullRequestsGrant?: { staged?: boolean }
}

export function usePermissionsWaiting(): { runs: boolean; pullRequests: boolean } {
  const { data } = useQuery({
    queryKey: ROW_KEY,
    queryFn: () => getJson<AppRow>(API),
    refetchInterval: 30_000,
    // The owner approves on another page and comes back: read again, never the cached row.
    refetchOnMount: 'always',
  })
  return {
    runs: data?.unattendedGrant?.staged === true,
    pullRequests: data?.pullRequestsGrant?.staged === true,
  }
}

/** Record what a refused start said, until the row is read again. */
export function markRunsWaiting(qc: QueryClient): void {
  qc.setQueryData<AppRow>(ROW_KEY, (row) => ({ ...row, unattendedGrant: { staged: true } }))
}

export function PermissionNotice({ text }: { text: string }) {
  const navigate = useNavigate()
  return (
    <div role="status" className="flex flex-wrap items-center gap-2 text-[13px] text-warn">
      <span>{text}</span>
      <Btn onClick={() => navigate(APPROVE_PATH)}>{i18nT('autoImprovement.permissionReview')}</Btn>
    </div>
  )
}
