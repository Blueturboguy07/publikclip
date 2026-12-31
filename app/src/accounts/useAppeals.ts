import { useEffect, useMemo, useState } from 'react'
import { appealsFromRawStatus } from '../desk/appeals'
import type { AppealItem, AppealMode, AppealSettings, AppealsSnapshot } from '../desk/appeals'
import type { DeskFeed } from '../desk/useDesk'
import { getBotBridge } from './bridge'
import type { AppealActionAnswer } from './bridge'

interface LocalAppealsStore {
  phase: 'idle' | 'loading' | 'ready' | 'failed'
  snapshot: AppealsSnapshot | null
  busy: string | null
  error: string | null
}

let store: LocalAppealsStore = {
  phase: 'idle',
  snapshot: null,
  busy: null,
  error: null
}

let inFlight: Promise<void> | null = null
const sending = new Set<string>()
const listeners = new Set<() => void>()

function emit() {
  for (const fn of listeners) fn()
}

function patch(next: Partial<LocalAppealsStore>) {
  store = { ...store, ...next }
  emit()
}

function replaceItemInStore(updated: AppealItem) {
  if (!store.snapshot) return
  const exists = store.snapshot.items.some((x) => x.submission_id === updated.submission_id)
  const items = exists
    ? store.snapshot.items.map((x) => (x.submission_id === updated.submission_id ? updated : x))
    : [updated, ...store.snapshot.items]
  patch({
    snapshot: {
      ...store.snapshot,
      items,
      total: items.length
    }
  })
}

export async function refreshAppeals(): Promise<void> {
  if (inFlight) return inFlight
  inFlight = (async () => {
    if (store.phase === 'idle') patch({ phase: 'loading' })
    const res = await getBotBridge().appealsList()
    if (!res.ok) {
      if (res.code === 'bot_preparing' && !store.snapshot) {
        patch({ phase: 'loading', error: null })
        return
      }
      patch({ phase: 'failed', error: res.error })
      return
    }
    patch({
      phase: 'ready',
      snapshot: res.snapshot,
      error: null
    })
  })().finally(() => {
    inFlight = null
  })
  return inFlight
}

/** AP37: `revision` is the version of the text the owner saw when they confirmed. */
export async function sendAppeal(id: string, revision?: number | null): Promise<AppealActionAnswer> {
  const item = store.snapshot?.items.find((a) => a.submission_id === id || a.cr_submission_id === id)
  const submissionId = item?.submission_id ?? id
  if (sending.has(submissionId)) {
    return { ok: false, code: 'send_in_progress', error: 'This appeal is already being sent.' }
  }

  const busy = `send:${submissionId}`
  sending.add(submissionId)
  try {
    patch({ busy })
    const res = await getBotBridge().appealSend(submissionId, revision ?? item?.draft_revision)
    if (res.appeal) {
      // A list request started before the send could still report the waiting state.
      await inFlight
      replaceItemInStore(res.appeal)
    }
    if (res.ok) await refreshAppeals()
    return res
  } finally {
    sending.delete(submissionId)
    if (store.busy === busy) patch({ busy: null })
  }
}

export async function skipAppeal(id: string): Promise<AppealActionAnswer> {
  patch({ busy: `skip:${id}` })
  const res = await getBotBridge().appealSkip(id)
  if (res.ok) {
    replaceItemInStore(res.appeal)
    await refreshAppeals()
    patch({ busy: null })
    return res
  }
  if (res.appeal) {
    replaceItemInStore(res.appeal)
  }
  patch({ busy: null })
  return res
}

export async function saveAppealsSettings(change: {
  mode?: AppealMode
  about?: string
}): Promise<{ ok: true; settings: AppealSettings } | { ok: false; error: string }> {
  patch({ busy: 'settings' })
  const res = await getBotBridge().appealsSettingsSet(change)
  if (!res.ok) {
    patch({ busy: null })
    return { ok: false, error: res.error }
  }
  if (store.snapshot) {
    patch({
      snapshot: { ...store.snapshot, settings: res.settings },
      busy: null
    })
  } else {
    patch({ busy: null })
  }
  return { ok: true, settings: res.settings }
}

export async function openAppealEvidenceFile(path: string): Promise<{ ok: true } | { ok: false; error: string }> {
  const res = await getBotBridge().appealOpenFile(path)
  if (!res.ok) return { ok: false, error: res.error }
  return { ok: true }
}

export function useAppeals(feed?: DeskFeed) {
  const [snap, setSnap] = useState<LocalAppealsStore>(store)

  useEffect(() => {
    const sync = () => setSnap(store)
    listeners.add(sync)
    if (store.phase === 'idle' && !inFlight) {
      void refreshAppeals()
    } else {
      sync()
    }
    return () => {
      listeners.delete(sync)
    }
  }, [])

  const remote = useMemo(
    () => (feed?.status ? appealsFromRawStatus(feed.status, feed.now) : null),
    [feed?.status, feed?.now]
  )

  const data: AppealsSnapshot | null = useMemo(() => {
    if (snap.snapshot && (snap.snapshot.items.length > 0 || !remote || remote.items.length === 0)) {
      return snap.snapshot
    }
    return remote ?? snap.snapshot
  }, [snap.snapshot, remote])

  return {
    phase: snap.phase,
    data,
    localReady: snap.phase === 'ready' && snap.snapshot !== null,
    busy: snap.busy,
    error: snap.error,
    refresh: refreshAppeals
  }
}
