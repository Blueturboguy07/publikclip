import { ai, aiChat, api } from '../api'
import { readDesk } from '../desk/source'
import { detectPreTurnAiIssue } from '../chat/controller'
import { createTauriChatAdapter } from '../chat/tauriAdapter'
import type { AiEngine } from '../types'
import type { LiveSetupState } from '../chat/types'
import type { ChatAdapter } from './controller'

/** CHAT-12: what the set-up chat's check does not look at, though no turn could be answered */
async function unusable(live: LiveSetupState): Promise<string | null> {
  const p = live.publik
  if (live.engine === 'publik' && p && !p.signed_in && p.provider !== 'publik') return 'publik is not connected on this computer.'
  if (live.engine === 'publik' && p && p.balance_micros !== null && p.balance_micros !== undefined && p.balance_micros <= 0 && (p.plan?.kind ?? 'none') === 'none') {
    return 'Your publik wallet has no balance.'
  }
  // the set-up chat's reading says "running" for any answer, so ask Ollama here
  if (live.engine === 'ollama') {
    const o = await api.checkOllama().catch(() => null)
    if (!o?.running) return 'Local Ollama is not running.'
  }
  if (live.engine === 'claude') {
    const e = await ai.engine().catch(() => null)
    if (e?.ok && e.claude_installed === false) return 'Claude Code is not installed on this computer.'
  }
  return null
}

export function createAdapter(): ChatAdapter {
  const setup = createTauriChatAdapter()
  return {
    // the engine and its key state, read the same way the set-up chat reads them
    async engine() {
      try {
        const live = await setup.readLiveState()
        const issue = detectPreTurnAiIssue(live)
        return { engine: live.engine, issue: issue?.message.replace(/ (or|Add your key)[^.]*guided[^.]*\./, '.') ?? (await unusable(live)), topUp: issue?.topUpUrl ?? null }
      } catch {
        return { engine: 'publik' as AiEngine, issue: null, topUp: null }
      }
    },
    readBot: readDesk,
    turn: (engine, messages, facts, tools) => aiChat.turn(engine, messages, facts, tools),
    cancel: () => aiChat.cancel(),
    load: () => aiChat.load(),
    save: (session) => aiChat.save(session),
    reset: () => aiChat.reset()
  }
}
