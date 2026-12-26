import { useState } from 'react'
import { openUrl } from '@tauri-apps/plugin-opener'
import { api, dollars } from '../api'
import type { PublikStatus } from '../types'

/**
 * The publik pieces onboarding, Settings and the studio share. The app opens
 * with Sign in with publik (the publik module's gate, src-tauri/src/publik.rs),
 * so by the time these render the person is signed in. What is left to show:
 * who is signed in, the plan or balance, and the one setting the module asks
 * for: how the app pays for AI (Connect your plan, or Use my own key).
 */

/**
 * What leaves the computer, in the same words on every screen (blind test: the
 * welcome said "two or three small text calls", but the JUDGE step also sends
 * still frames to a vision model). scoring/stage.py: transcript text of up to
 * 35 moments, then 5 to 12 small still frames (512 px wide) of each of the 12
 * best moments, and one short text call for each clip's music brief.
 */
export const DATA_LEAVES =
  'To pick your best moments, the scoring step sends parts of the transcript and small still ' +
  'frames from the video (5 to 12 for each of the 12 best moments) to an AI model: through ' +
  "Publik's servers with Publik API, or straight to Google with your own Gemini key. " +
  'With Ollama nothing leaves this computer. The video file itself, the sound, and all other ' +
  'steps stay on this computer.'

export const PUBLIK_DATA_PATH = DATA_LEAVES + ' You can switch to your own key at any time.'

export function hasPlan(p: PublikStatus | null): boolean {
  if (!p) return false
  return p.plan.kind !== 'none' || (p.balance_micros ?? 0) > 0
}

/** "Publik API · Plan: Basic" / "Publik API · $3.12" / "Publik API · $0.00". */
export function balanceLine(p: PublikStatus | null): string {
  if (!p) return 'Publik API'
  if (p.plan.kind === 'plan') return `Publik API · Plan: ${p.plan.label ?? 'Publik'}`
  const b = p.balance_micros
  return b == null ? 'Publik API' : `Publik API · ${dollars(b)}`
}

/** "Paying for AI with your publik plan" / "from your Publik balance" / "with your own key" / "not chosen yet". */
export function choiceLine(p: PublikStatus | null): string {
  if (p?.choice === 'publik') {
    // "your publik plan" was false for an account with no plan (blind test: the wallet said "No plan").
    return p.plan.kind === 'plan'
      ? `Paying for AI with your publik plan (${p.plan.label ?? 'publik'}).`
      : 'Paying for AI from your Publik balance.'
  }
  if (p?.choice === 'own_key') return 'Paying for AI with your own key.'
  return 'How this app pays for AI is not chosen yet.'
}

/** Signed in as @handle, the balance line, the wallet link. */
export function PublikReady({ publik }: { publik: PublikStatus }) {
  return (
    <div className="publik-ready">
      <p className="publik-balance mono">
        {publik.handle ? `Signed in as @${publik.handle}` : 'Signed in to Publik'} · {balanceLine(publik)}
      </p>
      <p className="publik-fine">{PUBLIK_DATA_PATH}</p>
      <div className="publik-actions">
        <button className="btn-secondary publik-link" onClick={() => openUrl(publik.wallet_url)}>
          Open your Publik wallet
        </button>
        <button className="btn-ghost publik-link" onClick={() => openUrl(publik.top_up_url)}>
          Add credit
        </button>
      </div>
    </div>
  )
}

/**
 * The setting the publik module asks for: set_choice("publik") after Connect
 * your plan, set_choice("own_key") after Use my own key. The gate asks no pay
 * question at start: after sign-in it stores "publik" when nothing is stored,
 * and the app offers a plan only when Publik API answers 402.
 */
export function PayChoice({
  publik,
  onChange
}: {
  publik: PublikStatus | null
  onChange: (p: PublikStatus) => void
}) {
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState<string | null>(null)

  async function choose(choice: 'publik' | 'own_key') {
    setBusy(true)
    setNote(null)
    try {
      onChange(await api.publikSetChoice(choice))
    } catch (err) {
      setNote(String(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="publik-choice">
      <p className="publik-fine">{choiceLine(publik)}</p>
      {/* Both quiet: the screen's one bright button is Continue (blind test: the
          bright "Use my own key" read as the next step). The choice in use shows ✓. */}
      <div className="publik-actions">
        <button
          className="btn-secondary"
          onClick={() => choose('publik')}
          disabled={busy || publik?.choice === 'publik'}
        >
          {publik?.choice === 'publik' ? '✓ Pay with publik' : 'Pay with publik'}
        </button>
        <button
          className="btn-secondary"
          onClick={() => choose('own_key')}
          disabled={busy || publik?.choice === 'own_key'}
        >
          {publik?.choice === 'own_key' ? '✓ Use my own key' : 'Use my own key'}
        </button>
      </div>
      {note && <p className="ig-message mono">{note}</p>}
    </div>
  )
}
