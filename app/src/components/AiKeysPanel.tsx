import { Icon } from '../desk/ui'
import { useEffect, useState } from 'react'
import { invoke, isTauri } from '@tauri-apps/api/core'
import { openUrl } from '@tauri-apps/plugin-opener'
import { ai, api } from '../api'
import type { PublikStatus } from '../types'
import { isTauriRuntime } from '../editor/bridge'
import type { LlmEngine } from '../accounts/bridge'
import { engineChoice } from '../accounts/engineChoice'
import { setLlmEngine, useBotApp } from '../accounts/useBotApp'
import { PayChoice, PublikReady } from './PublikCard'
import { PublikNotice } from './PublikNotice'

const ENGINES: [LlmEngine, string][] = [
  ['publik', 'Publik API'],
  ['claude', 'Claude Code'],
  ['gemini', 'Gemini key'],
  ['ollama', 'Local Ollama']
]

function PublikRow({ activeEngine }: { activeEngine: LlmEngine }) {
  const [publik, setPublik] = useState<PublikStatus | null>(null)
  const [switching, setSwitching] = useState(false)
  const [switchErr, setSwitchErr] = useState<string | null>(null)

  useEffect(() => {
    if (!isTauri()) return
    api
      .publikRefresh()
      .catch(() => api.publikStatus())
      .then(setPublik)
      .catch(() => setPublik(null))
  }, [])

  function switchToPublik() {
    setSwitching(true)
    setSwitchErr(null)
    void Promise.all([
      isTauri() ? api.publikSetChoice('publik').then(setPublik) : Promise.resolve(),
      isTauriRuntime()
        ? engineChoice(() => ai.setEngine('publik')).then(({ answer: res, newest }) => {
            if (!res.ok && newest) throw new Error(res.error)
          })
        : setLlmEngine('publik').then(({ ok, newest }) => {
            if (!ok && newest) throw new Error('the bot refused it')
          })
    ])
      .catch((e) => setSwitchErr(`Could not switch to Publik API: ${why(e)}`))
      .finally(() => setSwitching(false))
  }

  const publikChosen = Boolean(
    publik &&
    publik.signed_in &&
    (publik.choice === 'publik' || (activeEngine === 'publik' && publik.choice !== 'own_key'))
  )
  const balanceText =
    publik?.plan?.kind === 'plan'
      ? `Plan: ${publik.plan.label ?? 'Publik'}`
      : publik?.balance_micros != null
        ? `$${(publik.balance_micros / 1_000_000).toFixed(2)}`
        : null

  return (
    <div className="publik-row">
      {publikChosen && publik ? (
        <div className="publik-compact-bar">
          <div className="publik-compact-meta">
            <strong>{publik.handle ? `@${publik.handle}` : 'Signed in to Publik'}</strong>
            {balanceText && <span className="publik-compact-bal">{balanceText}</span>}
          </div>
          {publik.top_up_url && (
            <button type="button" className="btn-secondary publik-link" onClick={() => openUrl(publik.top_up_url)}>
              Add credit
            </button>
          )}
        </div>
      ) : (
        <>
          <p className="audit-label">
            Publik API · {publik === null ? (isTauri() ? 'Checking...' : 'Ready') : publik.handle ? `@${publik.handle}` : 'Signed in'}
          </p>
          {publik ? (
            <>
              <PublikReady publik={publik} />
              <PayChoice publik={publik} onChange={setPublik} />
              {publik.choice === 'own_key' && (
                <div style={{ marginTop: 10 }}>
                  <PublikNotice where="engine" busy={switching} onUse={switchToPublik} />
                  {switchErr && (
                    <p className="ux-settings-err" role="alert">
                      {switchErr}
                    </p>
                  )}
                </div>
              )}
            </>
          ) : (
            <p className="publik-fine">Signed in. Everything below is optional.</p>
          )}
        </>
      )}
    </div>
  )
}

function KeyHead({ title, url }: { title: string; url: string }) {
  return (
    <div className="key-head">
      <p className="audit-label">{title}</p>
      <button type="button" className="btn-link" onClick={() => openUrl(url)}>
        get key ↗
      </button>
    </div>
  )
}

/** One optional key: "saved" only after the app really stored it, the reason when it could not. */
function KeyField({ placeholder, command }: { placeholder: string; command: string }) {
  const [key, setKey] = useState('')
  const [saved, setSaved] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  return (
    <>
      <div className="ig-form">
        <input
          placeholder={placeholder}
          type="password"
          value={key}
          onChange={(e) => {
            setKey(e.target.value)
            setSaved(false)
          }}
          className="mono"
        />
        <button
          type="button"
          className="btn-secondary"
          disabled={!key.trim()}
          onClick={async () => {
            setErr(null)
            try {
              if (isTauri()) await invoke(command, { key })
              setSaved(true)
            } catch (e) {
              setSaved(false)
              setErr(`Key not saved: ${why(e)}`)
            }
          }}
        >
          {saved ? 'saved ✓' : 'save'}
        </button>
      </div>
      {err && (
        <p className="ux-settings-err" role="alert">
          {err}
        </p>
      )}
    </>
  )
}

const why = (e: unknown) => (e instanceof Error ? e.message : String(e))

export function AiKeysPanel() {
  const { llm, busy, error } = useBotApp()
  const [engineRefused, setEngineRefused] = useState(false)
  const [keyErr, setKeyErr] = useState<string | null>(null)
  const [key, setKey] = useState('')
  const [hasKey, setHasKey] = useState<boolean | null>(null)
  const [saved, setSaved] = useState(false)

  useEffect(() => {
    if (!isTauri()) return
    invoke<{ has_gemini_key: boolean }>('get_setup_state')
      .then((s) => setHasKey(s.has_gemini_key))
      .catch(() => {})
  }, [])

  async function save() {
    if (!key.trim()) return
    setKeyErr(null)
    try {
      if (isTauri()) await invoke('save_gemini_key', { key })
      setSaved(true)
      setHasKey(true)
    } catch (e) {
      setSaved(false)
      setKeyErr(`Key not saved: ${why(e)}`)
    }
  }

  const activeEngine: LlmEngine = llm ?? 'publik'

  return (
    <>
      <div className="ux-settings-section">
        <p className="audit-kicker">AI ENGINE</p>
        <div className="ux-engine-row" role="group" aria-label="AI engine">
          {ENGINES.map(([id, label]) => (
            <button
              key={id}
              type="button"
              className="ux-engine-pill"
              aria-pressed={activeEngine === id}
              disabled={Boolean(busy && busy.startsWith('llm:'))}
              onClick={() => {
                setEngineRefused(false)
                void setLlmEngine(id).then(({ ok, newest }) => newest && setEngineRefused(!ok))
              }}
            >
              {label}
            </button>
          ))}
        </div>
        {engineRefused && (
          <p className="ux-settings-err" role="alert">
            {error || 'The AI engine did not change. Try again.'}
          </p>
        )}
        <PublikRow activeEngine={activeEngine} />
      </div>

      <div className="ux-settings-section">
        <KeyHead title="YOUR OWN GEMINI KEY" url="https://aistudio.google.com/apikey" />
        <p className="ig-intro">
          Optional Google Gemini key. Saved privately on this computer, sent only to Google.{' '}
          {hasKey && <strong>Key saved{saved ? ' (updated)' : ''}.</strong>}
        </p>
        <div className="ig-form">
          <input
            placeholder="AIza…"
            type="password"
            value={key}
            onChange={(e) => {
              setKey(e.target.value)
              setSaved(false)
            }}
            onKeyDown={(e) => e.key === 'Enter' && void save()}
            className="mono"
          />
          <button type="button" className="btn-primary" onClick={() => void save()} disabled={!key.trim()}>
            <Icon name={saved ? 'check' : 'key'} />
            {saved ? 'SAVED ✓' : 'SAVE KEY'}
          </button>
        </div>
        {keyErr && (
          <p className="ux-settings-err" role="alert">
            {keyErr}
          </p>
        )}
      </div>

      <div className="ux-settings-section">
        <KeyHead title="PEXELS (STOCK VISUALS)" url="https://www.pexels.com/api/" />
        <KeyField placeholder="Pexels API key" command="save_pexels_key" />
        <KeyHead title="FREESOUND (SOUND EFFECTS)" url="https://freesound.org/apiv2/apply/" />
        <KeyField placeholder="Freesound API key" command="save_freesound_key" />
        <KeyHead title="JAMENDO (MUSIC)" url="https://devportal.jamendo.com/" />
        <KeyField placeholder="Jamendo client id" command="save_jamendo_key" />
        <p className="ig-message">Applies to new runs. Active runs keep their current AI.</p>
      </div>
    </>
  )
}
