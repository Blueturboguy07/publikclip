import { useEffect, useState } from 'react'
import { isTauri } from '@tauri-apps/api/core'
import { api } from '../api'
import type { UpdateNotice } from '../types'

export type SettingsTab = 'ai' | 'limits' | 'appeals' | 'data'

interface SettingsState {
  open: boolean
  tab: SettingsTab
}

let settingsState: SettingsState = { open: false, tab: 'ai' }
const settingsListeners = new Set<() => void>()

function emitSettings() {
  for (const fn of settingsListeners) fn()
}

/** Open the unified Settings sheet on any tab from any screen (UX1). */
export function openSettings(tab: SettingsTab = 'ai') {
  settingsState = { open: true, tab }
  emitSettings()
}

export function closeSettings() {
  if (!settingsState.open) return
  settingsState = { ...settingsState, open: false }
  emitSettings()
}

export function useSettingsState(): SettingsState {
  const [snap, setSnap] = useState<SettingsState>(settingsState)
  useEffect(() => {
    const sync = () => setSnap(settingsState)
    settingsListeners.add(sync)
    sync()
    return () => {
      settingsListeners.delete(sync)
    }
  }, [])
  return snap
}

/* ---------- Shared Update Notice store (shown on every screen, UX2) ---------- */

export interface AppUpdateState {
  notice: UpdateNotice | null
  checking: boolean
  dismissed: boolean
  error: string | null
  checkedAt: number | null
}

let updateState: AppUpdateState = {
  notice: null,
  checking: false,
  dismissed: false,
  error: null,
  checkedAt: null
}
let autoChecked = false
const updateListeners = new Set<() => void>()

function emitUpdate() {
  for (const fn of updateListeners) fn()
}

function patchUpdate(next: Partial<AppUpdateState>) {
  updateState = { ...updateState, ...next }
  emitUpdate()
}

export async function checkAppUpdateNow(force = false): Promise<UpdateNotice | null> {
  if (!isTauri()) {
    patchUpdate({ checking: false, error: null, checkedAt: Date.now() })
    return updateState.notice
  }
  if (updateState.checking) return updateState.notice
  patchUpdate({ checking: true, error: null, ...(force ? { dismissed: false } : {}) })
  try {
    const notice = await api.checkUpdate()
    patchUpdate({ notice, checking: false, error: null, checkedAt: Date.now() })
    return notice
  } catch (err) {
    patchUpdate({
      checking: false,
      error: err instanceof Error ? err.message : 'Update check failed.',
      checkedAt: Date.now()
    })
    return null
  }
}

export function dismissAppUpdate() {
  patchUpdate({ dismissed: true })
}

export function useAppUpdate(): AppUpdateState {
  const [snap, setSnap] = useState<AppUpdateState>(updateState)
  useEffect(() => {
    const sync = () => setSnap(updateState)
    updateListeners.add(sync)
    sync()
    if (!autoChecked && isTauri()) {
      autoChecked = true
      void checkAppUpdateNow(false)
    }
    return () => {
      updateListeners.delete(sync)
    }
  }, [])
  return snap
}

/* ---------- Chat setup launcher (CH1) ---------- */
const chatOpenListeners = new Set<() => void>()

export function openChatSetup() {
  closeSettings()
  chatOpenListeners.forEach((fn) => fn())
}

export function subscribeOpenChatSetup(fn: () => void): () => void {
  chatOpenListeners.add(fn)
  return () => {
    chatOpenListeners.delete(fn)
  }
}
