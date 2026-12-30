import { useEffect, useRef, useState } from 'react'
import { openUrl } from '@tauri-apps/plugin-opener'
import { api } from '../api'
import type { PublikStatus } from '../types'
import { DATA_LEAVES, PayChoice, PublikReady } from './PublikCard'

/**
 * Three beats: what this is → pick the brain (publik API preselected, your
 * own Gemini key, or local Ollama) → go. The optional Instagram feedback
 * module gets its own guided flow later (Settings → Connect Instagram), so
 * first-run stays under a minute.
 *
 * Sign in with publik happened before this screen: the publik module's gate
 * (src-tauri/src/publik.rs) runs before the main window opens. It shows no pay
 * screen: it stores publik as the way the app pays for AI. The publik card here
 * shows that choice and lets the person change it (Use my own key).
 */

interface Props {
  onDone: () => void
}

/** The last page: where bug reports and ideas go. The texts and the picture are the ones of publik-report.js. */
function Feedback({ onDone }: Props) {
  const words = PublikReport.stepWords()
  const bug = useRef<HTMLSpanElement>(null)
  useEffect(() => bug.current?.replaceChildren(PublikReport.icon(28)), [])
  const done = () => {
    PublikReport.stepSeen()
    onDone()
  }
  return (
    <section className="ob-step">
      <span className="ob-bug" ref={bug} />
      <h2 className="ob-h2">{words.title}</h2>
      <p className="ob-body">
        {words.text}
        <strong>{words.reply}</strong>
      </p>
      <div className="publik-actions">
        <button className="btn-primary" autoFocus onClick={done}>
          {words.ok}
        </button>
        <button
          className="btn-secondary"
          onClick={() => {
            done()
            PublikReport.openReport()
          }}
        >
          {words.send}
        </button>
      </div>
    </section>
  )
}

export default function Onboarding({ onDone }: Props) {
  const [step, setStep] = useState(0)
  const [key, setKey] = useState('')
  const [saved, setSaved] = useState(false)
  const [ollama, setOllama] = useState<{ running: boolean; models: string[] } | null>(null)
  const [brain, setBrain] = useState<'publik' | 'gemini' | 'ollama'>('publik')
  const [publik, setPublik] = useState<PublikStatus | null>(null)

  useEffect(() => {
    api.checkOllama().then(setOllama).catch(() => setOllama({ running: false, models: [] }))
    api
      .publikRefresh()
      .catch(() => api.publikStatus())
      .then(setPublik)
      .catch(() => null)
  }, [])

  async function saveKey() {
    if (!key.trim()) return
    await api.saveGeminiKey(key)
    setSaved(true)
    api.publikStatus().then(setPublik).catch(() => null)
  }

  return (
    <div className="onboarding">
      <div className="grain" />
      {step === 0 && (
        <section className="ob-step" key="s0">
          <p className="ob-kicker">publikclip</p>
          <h1 className="ob-title">
            THE CLIPPER
            <br />
            THAT SHOWS
            <br />
            ITS WORK<span className="amber">.</span>
          </h1>
          <p className="ob-body">
            Long video in, vertical clips out. Speech, laughter, speakers, and camera
            moves are all computed <em>on this machine</em>, and every score comes with
            the full audit trail of how it was made.
          </p>
          <p className="ob-fine">{DATA_LEAVES}</p>
          <button className="btn-primary" onClick={() => setStep(1)}>
            Set it up
          </button>
        </section>
      )}
      {step === 1 && (
        <section className="ob-step" key="s1">
          <p className="ob-kicker">01 / the scoring brain</p>
          <h2 className="ob-h2">Pick how moments get judged</h2>
          <p className="ig-intro">
            You are signed in to publik, so there is no key or token to find: press Continue.
          </p>
          <div className="ob-cards">
            <div
              className={`ob-card ${brain === 'publik' ? '' : 'dim'} ${publik?.choice === 'publik' ? 'done' : ''}`}
              onClick={() => setBrain('publik')}
            >
              <h3>publik API <span className="chip chip-amber">preselected</span></h3>
              {publik ? (
                <>
                  <PublikReady publik={publik} />
                  <PayChoice publik={publik} onChange={setPublik} />
                </>
              ) : (
                <p className="publik-fine mono">Reading your publik account…</p>
              )}
            </div>
            <div
              className={`ob-card ${brain === 'gemini' ? '' : 'dim'} ${saved ? 'done' : ''}`}
              onClick={() => setBrain('gemini')}
            >
              <h3>Your own Gemini key</h3>
              <p>
                Prefer your own Google key?{' '}
                <button className="btn-link" onClick={() => openUrl('https://aistudio.google.com/apikey')}>
                  Get a free key ↗
                </button>{' '}
                and paste it here; publikclip then talks to Google directly.
              </p>
              <div className="ob-key-row">
                <input
                  type="password"
                  placeholder="AIza…"
                  value={key}
                  onChange={(e) => setKey(e.target.value)}
                  onKeyDown={(e) => e.key === 'Enter' && saveKey()}
                />
                <button className="btn-secondary" onClick={saveKey} disabled={!key.trim()}>
                  {saved ? 'Saved ✓' : 'Save'}
                </button>
              </div>
            </div>
            <div
              className={`ob-card ${ollama?.running && brain === 'ollama' ? '' : 'dim'}`}
              onClick={() => setBrain('ollama')}
            >
              <h3>
                Ollama <span className={`led ${ollama?.running ? 'led-on' : 'led-off'}`} />
              </h3>
              <p>
                {ollama === null
                  ? 'Checking…'
                  : ollama.running
                    ? `Running locally (${ollama.models.filter((m) => !m.includes('embed')).slice(0, 2).join(', ') || 'no chat models'}). Zero cost, fully offline — scores are labeled "local estimate" because small models judge humor less reliably.`
                    : 'Not detected. Install ollama.com and pull a model (e.g. llama3.1:8b) to run fully offline.'}
              </p>
            </div>
          </div>
          <p className="ob-fine">
            You can switch per-run. Everything else — transcription, laughter
            detection, speaker tracking, rendering — is local either way.
          </p>
          {/* In view at 1280 x 800 too (blind test: it was below the window edge). */}
          <div className="ob-next">
            <button className="btn-primary" onClick={() => setStep(2)}>
              Continue
            </button>
          </div>
        </section>
      )}
      {step === 2 && (
        <section className="ob-step" key="s2">
          <p className="ob-kicker">02 / one honest warning</p>
          <h2 className="ob-h2">First run downloads the models</h2>
          <p className="ob-body">
            The first run downloads about <span className="mono">5 GB</span> of open speech
            and audio models and their tools, one time, into the publikclip folder in your
            home folder (<span className="mono">.publikclip</span>). A run then takes about
            2 to 4 minutes for each minute of video on this computer. Every step is saved
            when it finishes: if a run stops, Try again continues from the last finished step.
          </p>
          <p className="ob-fine">
            To remove publikclip fully, remove the app and then delete the{' '}
            <span className="mono">.publikclip</span> folder in your home folder (on Windows,
            the uninstaller asks).
          </p>
          <button className="btn-primary" onClick={() => setStep(3)}>
            Continue
          </button>
        </section>
      )}
      {step === 3 && <Feedback onDone={onDone} />}
    </div>
  )
}
