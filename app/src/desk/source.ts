import { invoke, isTauri } from '@tauri-apps/api/core'
import { openUrl } from '@tauri-apps/plugin-opener'
import type { DeskAnswer } from './types'

const failed = (message: string): DeskAnswer => ({ ok: false, error: 'app', message })

/** One read of the bot's state. Never throws: a failure is an answer the screen can show. */
export async function readDesk(): Promise<DeskAnswer> {
  try {
    if (isTauri()) return await invoke<DeskAnswer>('desk_read')
    if (import.meta.env.DEV) {
      const r = await fetch('/__desk')
      if (r.ok) return (await r.json()) as DeskAnswer
    }
    return failed('The bot can only be read from the publikclip app.')
  } catch {
    return failed('The autoclip add-on did not answer.')
  }
}

/** Opens a post in the person's own browser. Only https addresses. */
export function openLink(url: string) {
  if (!url.startsWith('https://')) return
  if (isTauri()) openUrl(url).catch(() => undefined)
  else window.open(url, '_blank', 'noopener')
}
