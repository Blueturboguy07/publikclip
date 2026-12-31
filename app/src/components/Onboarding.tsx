import { useCallback, useEffect, useRef, useState } from 'react'
import type { DragEvent } from 'react'
import { isTauri } from '@tauri-apps/api/core'
import { getCurrentWebview } from '@tauri-apps/api/webview'
import { open as openFileDialog } from '@tauri-apps/plugin-dialog'
import { api, dollars } from '../api'
import { VIDEO_EXTENSIONS, pickVideo } from '../files'
import type { PublikStatus } from '../types'
import { AccBtn as Btn } from '../accounts/AccBtn'
import { formatHandle, stateLabel, stateTone } from '../accounts/bridge'
import type { BotNextSuccess, LlmEngine } from '../accounts/bridge'
import { BusinessContextPanel } from '../accounts/BusinessContextPanel'
import { ConnectPanel } from '../accounts/ConnectDialog'
import './payouts.css'
import { PlatformMark, platformLabel } from '../accounts/PlatformMark'
import { fetchBotNext, setLlmEngine, useBotApp } from '../accounts/useBotApp'
import KeyModal from './KeyModal'
import { openChatSetup } from './settingsStore'
import { PUBLIK_DATA_PATH } from './PublikCard'
import { PublikNotice } from './PublikNotice'
import '../accounts/accounts.css'
import './ux-a.css'

/**
 * Single first-start screen (OB1):
 * - Drop or pick a video right here, OR click YouTube / Instagram / TikTok to connect.
 * - Publik API is the clear main AI choice, already selected, with a small "Use my own AI" link.
 * - Privacy facts sit behind a "What is sent?" link so the screen stays the same size in every state.
 * - Always skippable via one Skip control; never blocks the editor.
 * - Publik sign-in gate stays before this screen.
 */

interface Props {
  onDone: (dest?: 'home' | 'studio') => void
  onStartVideo?: (source: string, llm: LlmEngine) => void
  onOpenChat?: () => void
}

const OWN_AI_OPTIONS: [Exclude<LlmEngine, 'publik'>, string][] = [
  ['claude', 'Claude Code'],
  ['gemini', 'Gemini key'],
  ['ollama', 'Local Ollama']
]

function buildAgentPrompt(next: BotNextSuccess): string {
  // UX87: a fresh terminal does not know `autoclip`, so every line carries the full path
  const full = (command: string) => (next.cli ? command.replace(/^autoclip(?=\s|$)/, () => `"${next.cli}"`) : command)
  const first = full(next.commands[0] ?? 'autoclip app next')
  return [
    'Set up PublikClip on this computer from the terminal.',
    ...(next.cli ? [`The autoclip command is this file: "${next.cli}"`] : []),
    `Current stage: ${next.stage}.`,
    `Start with: ${first}`,
    `After each step run: ${full('autoclip app next')}`,
    'Ask me before you turn posting on. Only I can enter passwords or codes in PublikClip.',
    `To request account setup run: ${full('autoclip app connect-run-start')}`,
    `Read setup progress with: ${full('autoclip app connect-run-status')}`
  ].join('\n')
}

function publikMetaLine(publik: PublikStatus | null): string | null {
  if (!publik?.signed_in || publik.provider !== 'publik') return null
  const parts: string[] = []
  if (publik.handle) parts.push(`@${publik.handle}`)
  if (publik.plan.kind === 'plan') parts.push(`Plan: ${publik.plan.label ?? 'Publik'}`)
  else if (publik.balance_micros != null) parts.push(dollars(publik.balance_micros))
  return parts.length > 0 ? parts.join(' · ') : null
}

export default function Onboarding({ onDone, onStartVideo, onOpenChat }: Props) {
  const { llm, accounts, busy, error: botError } = useBotApp()
  const [engine, setEngine] = useState<LlmEngine>(llm ?? 'publik')
  const [engineChosen, setEngineChosen] = useState(false)
  const [engineErr, setEngineErr] = useState(false)
  const [showOwnAi, setShowOwnAi] = useState(Boolean(llm && llm !== 'publik'))
  const [showPrivacy, setShowPrivacy] = useState(false)
  const [bizCount, setBizCount] = useState(0)
  const [showAgent, setShowAgent] = useState(false)
  const [agentNext, setAgentNext] = useState<BotNextSuccess | null>(null)
  const [agentBusy, setAgentBusy] = useState(false)
  const [agentCopied, setAgentCopied] = useState(false)
  const [agentErr, setAgentErr] = useState<string | null>(null)
  const [publik, setPublik] = useState<PublikStatus | null>(null)
  const [ollama, setOllama] = useState<{ running: boolean; models: string[] } | null>(null)
  const [hasKey, setHasKey] = useState(false)
  const [showKeyModal, setShowKeyModal] = useState(false)
  const [previewKey, setPreviewKey] = useState('')
  const [previewSaved, setPreviewSaved] = useState(false)
  const [videoUrl, setVideoUrl] = useState('')
  const [dragging, setDragging] = useState(false)
  const [videoNotice, setVideoNotice] = useState<string | null>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const engineRef = useRef<LlmEngine>(engine)
  engineRef.current = engine

  useEffect(() => {
    if (llm && !engineChosen) {
      setEngine(llm)
      if (llm !== 'publik') setShowOwnAi(true)
    }
  }, [llm, engineChosen])

  useEffect(() => {
    if (!isTauri()) return
    void api.publikStatus().then(setPublik).catch(() => {})
    void api
      .setupState()
      .then((s) => {
        setHasKey(Boolean(s.has_gemini_key))
      })
      .catch(() => {})
  }, [])

  useEffect(() => {
    if (engine !== 'ollama' || !isTauri()) return
    void api.checkOllama().then(setOllama).catch(() => setOllama({ running: false, models: [] }))
  }, [engine])

  const launchVideo = useCallback(
    (source: string) => {
      const trimmed = source.trim()
      if (!trimmed) return
      if (onStartVideo) {
        onStartVideo(trimmed, engineRef.current)
      } else {
        onDone()
      }
    },
    [onDone, onStartVideo]
  )

  useEffect(() => {
    if (!isTauri()) return
    let dead = false
    let unlisten: (() => void) | undefined
    void getCurrentWebview()
      .onDragDropEvent((ev) => {
        const t = ev.payload.type
        if (t === 'enter' || t === 'over') setDragging(true)
        else if (t === 'leave') setDragging(false)
        else if (t === 'drop') {
          setDragging(false)
          const match = pickVideo(ev.payload.paths)
          if (match) {
            setVideoNotice(null)
            launchVideo(match)
          } else {
            setVideoNotice('Drop a video file (mp4, mov, mkv, webm).')
          }
        }
      })
      .then((fn) => {
        if (dead) fn()
        else unlisten = fn
      })
    return () => {
      dead = true
      unlisten?.()
    }
  }, [launchVideo])

  /** The stored AI while a choice is on its way. */
  const storedEngine = useRef<LlmEngine | null>(null)
  const chooseEngine = async (next: LlmEngine) => {
    storedEngine.current ??= engine
    setEngineErr(false)
    setEngine(next)
    setEngineChosen(true)
    if (next === 'publik') setShowOwnAi(false)
    else setShowOwnAi(true)
    const { ok, newest } = await setLlmEngine(next)
    if (ok) storedEngine.current = next
    if (!newest) return
    if (!ok) {
      setEngine(storedEngine.current) // refused: the choice on screen stays the stored one
      setEngineErr(true)
    }
    storedEngine.current = null
  }

  const pickLocalVideo = async () => {
    if (!isTauri()) {
      fileInputRef.current?.click()
      return
    }
    const picked = await openFileDialog({
      multiple: false,
      filters: [{ name: 'Video', extensions: [...VIDEO_EXTENSIONS] }]
    })
    if (typeof picked === 'string' && picked) {
      setVideoNotice(null)
      launchVideo(picked)
    }
  }

  const handleBrowserDrop = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault()
    setDragging(false)
    const files = Array.from(e.dataTransfer.files)
    const names = files.map((f) => f.name)
    const hit = pickVideo(names)
    if (hit) {
      setVideoNotice(null)
      launchVideo(hit)
    } else if (files.length > 0) {
      setVideoNotice('Drop a video file (mp4, mov, mkv, webm).')
    }
  }

  const keyReady = isTauri() ? hasKey : previewSaved
  const llmBusy = Boolean(busy && busy.startsWith('llm:'))
  const meta = publikMetaLine(publik)
  const hasProgress = accounts.length > 0 || bizCount > 0
  const nextDest: 'home' | 'studio' = accounts.length > 0 ? 'home' : 'studio'

  const toggleAgentPanel = async () => {
    const opening = !showAgent
    setShowAgent(opening)
    if (opening && !agentNext && !agentBusy) {
      setAgentBusy(true)
      setAgentErr(null)
      const res = await fetchBotNext()
      setAgentBusy(false)
      if (res.ok) setAgentNext(res)
      else setAgentErr(res.error)
    }
  }

  const copyAgentPrompt = async () => {
    setAgentErr(null)
    let latest = agentNext
    if (!latest) {
      setAgentBusy(true)
      const res = await fetchBotNext()
      setAgentBusy(false)
      if (!res.ok) {
        setAgentErr(res.error)
        return
      }
      latest = res
      setAgentNext(res)
    }
    const text = buildAgentPrompt(latest)
    try {
      await navigator.clipboard.writeText(text)
      setAgentCopied(true)
      window.setTimeout(() => setAgentCopied(false), 2500)
    } catch {
      setAgentErr('Clipboard blocked. Copy from the command below.')
    }
  }

  return (
    <div className="ob-shell">
      <div className="ob-card">
        <header className="ob-top">
          <span className="ob-brand">publikclip</span>
          <div className="ob-top-acts">
            <Btn main={hasProgress} onClick={() => onDone(nextDest)}>
              {hasProgress ? 'Continue' : 'Skip'}
            </Btn>
          </div>
        </header>

        <main className="ob-single">
          <div className="ob-head">
            <h1>Start clipping</h1>
            <p>Let chat set up accounts, platforms, and limits, or start by hand below.</p>
          </div>

          <section className="ux-auto-hero" aria-label="Automatic setup" data-testid="onboarding-auto-setup">
            <div className="ux-auto-hero-copy">
              <strong>Automatic setup</strong>
              <span>Fastest path: connect accounts, choose platforms, and set safe limits in one chat.</span>
            </div>
            <div className="ux-auto-hero-acts">
              <Btn main={!hasProgress} onClick={() => (onOpenChat ? onOpenChat() : openChatSetup())}>
                Set up by chat
              </Btn>
            </div>
          </section>

          <div className="ob-grid">
            <div className="ob-col-main">
          <section className="ob-block ob-block-video" aria-label="Start with a video">
            <span className="ob-label">Video</span>
            <div
              className={dragging ? 'ob-drop ob-drop-over' : 'ob-drop'}
              onDragOver={(e) => {
                e.preventDefault()
                setDragging(true)
              }}
              onDragLeave={() => setDragging(false)}
              onDrop={handleBrowserDrop}
            >
              <div className="ob-drop-row">
                <span className="ob-drop-text">Drop a video here</span>
                <Btn onClick={() => void pickLocalVideo()}>
                  Pick video
                </Btn>
              </div>
              <form
                className="ob-url-row"
                onSubmit={(e) => {
                  e.preventDefault()
                  launchVideo(videoUrl)
                }}
              >
                <input
                  type="text"
                  className="acc-input ob-url-input"
                  value={videoUrl}
                  onChange={(e) => setVideoUrl(e.target.value)}
                  placeholder="Or paste a video link"
                  aria-label="Video link"
                />
                <Btn type="submit" disabled={!videoUrl.trim()}>
                  Clip
                </Btn>
              </form>
              <input
                ref={fileInputRef}
                type="file"
                accept="video/*"
                hidden
                onChange={(e) => {
                  const f = e.target.files?.[0]
                  if (f) launchVideo(f.name)
                }}
              />
              <p className="ux-ob-hint">Starts right away. First run downloads models (~5 GB).</p>
            </div>
            {videoNotice && <p className="acc-wait-note">{videoNotice}</p>}
          </section>

          <section className="ob-block ob-block-connect" aria-label="Connect an account">
            <span className="ob-label">Connect account</span>
            <ConnectPanel inline />

            {accounts.length > 0 && (
              <ul className="ob-acct-list" aria-label="Connected accounts">
                {accounts.map((a) => {
                  const tone = stateTone({ state: a.state, active: a.active })
                  return (
                    <li key={a.id} className="ob-acct-row">
                      <PlatformMark platform={a.platform} />
                      <span className="acc-handle">{formatHandle(a.platform, a.handle)}</span>
                      <span className="ob-acct-plat">{platformLabel(a.platform)}</span>
                      <span className={`acc-badge acc-tone-${tone}`}>
                        <span className="acc-dot" aria-hidden="true" />
                        {stateLabel({ state: a.state, active: a.active })}
                      </span>
                    </li>
                  )
                })}
              </ul>
            )}
          </section>

            </div>

            <div className="ob-col-biz">
              <BusinessContextPanel llm={engine} variant="onboarding" onSourcesCountChange={setBizCount} />

          <section className="ob-block ob-block-ai" aria-label="AI engine">
            <span className="ob-label">AI</span>

            {engine === 'publik' ? (
              <div className="ob-publik-panel" data-publik-selected="true">
                <div className="ob-publik-head">
                  <strong className="ob-publik-title">Publik API</strong>
                  <span className="ob-publik-tag">Selected</span>
                  {meta && <span className="ob-publik-meta">{meta}</span>}
                </div>
                <p className="ob-publik-line">
                  Includes live IG/TikTok research and ready-to-use AI. No key needed.
                </p>
              </div>
            ) : (
              <PublikNotice
                where="engine"
                busy={llmBusy}
                onUse={() => void chooseEngine('publik')}
              />
            )}

            <div className="ob-ai-links">
              <button
                type="button"
                className="ob-text-link"
                aria-expanded={showOwnAi}
                onClick={() => setShowOwnAi((v) => !v)}
              >
                Use my own AI
              </button>
              <button
                type="button"
                className="ob-text-link"
                aria-expanded={showPrivacy}
                onClick={() => setShowPrivacy((v) => !v)}
              >
                What is sent?
              </button>
              <button
                type="button"
                className="ob-text-link"
                aria-expanded={showAgent}
                onClick={() => void toggleAgentPanel()}
              >
                Set up with your own agent
              </button>
            </div>

            {showAgent && (
              <div className="ob-inline-cfg ux-agent-box">
                <span className="ob-cfg-status">
                  {agentBusy
                    ? 'Reading next setup step...'
                    : agentNext
                      ? `Next step: ${typeof agentNext.raw.summary === 'string' ? agentNext.raw.summary : agentNext.stage}`
                      : 'Copies the setup steps for your agent.'}
                </span>
                <Btn main disabled={agentBusy} onClick={() => void copyAgentPrompt()}>
                  {agentCopied ? 'Copied' : 'Copy agent prompt'}
                </Btn>
                {agentErr && <p className="ux-settings-err">{agentErr}</p>}
              </div>
            )}

            {showOwnAi && (
              <div className="ob-seg" role="radiogroup" aria-label="Other AI options">
                {OWN_AI_OPTIONS.map(([id, label]) => (
                  <button
                    key={id}
                    type="button"
                    role="radio"
                    aria-checked={engine === id}
                    className={engine === id ? 'ob-seg-btn ob-seg-on' : 'ob-seg-btn'}
                    disabled={llmBusy}
                    onClick={() => void chooseEngine(id)}
                  >
                    {label}
                  </button>
                ))}
              </div>
            )}

            {engineErr && (
              <p className="ux-settings-err" role="alert">
                {botError || 'The AI did not change. Try again.'}
              </p>
            )}

            {engine === 'gemini' && (
              <div className="ob-inline-cfg">
                {isTauri() ? (
                  <>
                    <span className="ob-cfg-status">
                      {keyReady ? 'Gemini key saved.' : 'No Gemini key saved yet.'}
                    </span>
                    <Btn onClick={() => setShowKeyModal(true)}>{keyReady ? 'Change key' : 'Add key'}</Btn>
                  </>
                ) : (
                  <form
                    className="ob-url-row"
                    onSubmit={(e) => {
                      e.preventDefault()
                      if (previewKey.trim()) setPreviewSaved(true)
                    }}
                  >
                    <input
                      type="password"
                      className="acc-input ob-url-input"
                      value={previewKey}
                      onChange={(e) => {
                        setPreviewKey(e.target.value)
                        setPreviewSaved(false)
                      }}
                      placeholder="AIza..."
                      aria-label="Gemini API key"
                    />
                    <Btn type="submit" disabled={!previewKey.trim()}>
                      Save key
                    </Btn>
                  </form>
                )}
              </div>
            )}

            {engine === 'ollama' && (
              <div className="ob-inline-cfg">
                <span className="ob-cfg-status">
                  {ollama === null
                    ? 'Runs locally with Ollama.'
                    : ollama.running
                      ? `Ollama running (${ollama.models.length} model${ollama.models.length === 1 ? '' : 's'}).`
                      : 'Ollama is not running yet.'}
                </span>
              </div>
            )}

            {showPrivacy && (
              <p className="ob-privacy" role="note">
                {PUBLIK_DATA_PATH}
              </p>
            )}
          </section>
            </div>
          </div>
        </main>
      </div>

      {showKeyModal && (
        <KeyModal
          onClose={() => {
            setShowKeyModal(false)
            if (isTauri()) {
              void api.setupState().then((s) => setHasKey(Boolean(s.has_gemini_key))).catch(() => {})
              void api.publikStatus().then(setPublik).catch(() => {})
            }
          }}
        />
      )}
    </div>
  )
}
