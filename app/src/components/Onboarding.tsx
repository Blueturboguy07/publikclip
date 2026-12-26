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
import type { LlmEngine } from '../accounts/bridge'
import { ConnectPanel } from '../accounts/ConnectDialog'
import { PlatformMark, platformLabel } from '../accounts/PlatformMark'
import { setLlmEngine, useBotApp } from '../accounts/useBotApp'
import KeyModal from './KeyModal'
import { PUBLIK_DATA_PATH } from './PublikCard'
import { PublikNotice } from './PublikNotice'
import '../accounts/accounts.css'

/**
 * Single first-start screen (OB1):
 * - Drop or pick a video right here, OR click YouTube / Instagram / TikTok to connect.
 * - Publik API is the clear main AI choice, already selected, with a small "Use my own AI" link.
 * - Privacy facts sit behind a "What is sent?" link so the screen stays the same size in every state.
 * - Always skippable via one Skip control; never blocks the editor.
 * - Publik sign-in gate stays before this screen.
 */

interface Props {
  onDone: () => void
  onStartVideo?: (source: string, llm: LlmEngine) => void
}

const OWN_AI_OPTIONS: [Exclude<LlmEngine, 'publik'>, string][] = [
  ['claude', 'Own Claude Code'],
  ['gemini', 'Own Gemini key'],
  ['ollama', 'Local Ollama']
]

function publikMetaLine(publik: PublikStatus | null): string | null {
  if (!publik?.signed_in || publik.provider !== 'publik') return null
  const parts: string[] = []
  if (publik.handle) parts.push(`@${publik.handle}`)
  if (publik.plan.kind === 'plan') parts.push(`Plan: ${publik.plan.label ?? 'Publik'}`)
  else if (publik.balance_micros != null) parts.push(dollars(publik.balance_micros))
  return parts.length > 0 ? parts.join(' · ') : null
}

export default function Onboarding({ onDone, onStartVideo }: Props) {
  const { llm, accounts, busy } = useBotApp()
  const [engine, setEngine] = useState<LlmEngine>(llm ?? 'publik')
  const [engineChosen, setEngineChosen] = useState(false)
  const [showOwnAi, setShowOwnAi] = useState(Boolean(llm && llm !== 'publik'))
  const [showPrivacy, setShowPrivacy] = useState(false)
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

  const chooseEngine = async (next: LlmEngine) => {
    setEngine(next)
    setEngineChosen(true)
    if (next === 'publik') setShowOwnAi(false)
    else setShowOwnAi(true)
    await setLlmEngine(next)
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

  return (
    <div className="ob-shell">
      <div className="ob-card">
        <header className="ob-top">
          <span className="ob-brand">publikclip</span>
          <Btn onClick={onDone}>Skip</Btn>
        </header>

        <main className="ob-single">
          <div className="ob-head">
            <h1>Start clipping</h1>
          </div>

          <section className="ob-block" aria-label="Start with a video">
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
                <Btn main onClick={() => void pickLocalVideo()}>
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
            </div>
            {videoNotice && <p className="acc-wait-note">{videoNotice}</p>}
          </section>

          <section className="ob-block" aria-label="Connect an account">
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

          <section className="ob-block" aria-label="AI engine">
            <span className="ob-label">AI</span>

            {engine === 'publik' ? (
              <div className="ob-publik-panel" data-publik-selected="true">
                <div className="ob-publik-head">
                  <strong className="ob-publik-title">Publik API</strong>
                  <span className="ob-publik-tag">Selected</span>
                  {meta && <span className="ob-publik-meta">{meta}</span>}
                </div>
                <p className="ob-publik-line">
                  Live research on what is working on Instagram and TikTok before the cut, plus AI with no key to set up.
                </p>
                <p className="ob-publik-line ob-publik-muted">
                  Without Publik API there is no research pass and you set up your own key or local agent.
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
            </div>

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
