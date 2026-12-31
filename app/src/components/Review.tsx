import { useEffect, useState } from 'react'
import { openUrl } from '@tauri-apps/plugin-opener'
import { api, dollars } from '../api'
import { opened } from '../report'
import { jobName } from '../runhelp'
import type { JobResults } from '../types'
import { isTauriRuntime } from '../editor/bridge'
import { ENGINE_CAMERA_MODES, ENGINE_CAPTION_PRESETS } from '../editor/styles'
import ClipEditor from './ClipEditor'
import { safeReferences } from './researchSteps'
import './research.css'
import '../editor/editor.css'

interface Props {
  results: JobResults
  /** opens on this clip instead of the first one */
  clip?: number | null
  /** the clip to show first (after a restyle: the clip that was open) */
  initialSelected?: number
  /** real bot clip id when opened from a bot clip row; absent for local Studio jobs */
  clipId?: string | null
  /** the screen the back button leads to */
  backTo: string
  onBack: () => void
  onRestyle: (captions: string, camera: string, selected: number) => void
}

export default function Review({
  results,
  clip: first,
  initialSelected = 0,
  clipId,
  backTo,
  onBack,
  onRestyle
}: Props) {
  const clips = results.score?.clips ?? []
  const outputs = results.render?.outputs ?? []
  const [selected, setSelected] = useState(() => {
    if (first != null) {
      const byOut = outputs.findIndex((o) => o.clip === first)
      if (byOut >= 0) return byOut
      if (clips[first]) return first
    }
    return initialSelected < clips.length ? initialSelected : 0
  })
  const [showScore, setShowScore] = useState(false)
  const [ig, setIg] = useState<{ connected: boolean; username?: string } | null>(null)
  const [linkUrl, setLinkUrl] = useState('')
  const [linking, setLinking] = useState(false)
  const [linkMsg, setLinkMsg] = useState<string | null>(null)
  const currentPreset = results.render?.caption_preset ?? 'classic'
  // Not known for clips of 0.2.14 and older: then every style can be asked for, also the same one.
  const currentCamera = results.render?.camera_settings?.speaker_change
  const [restyleCap, setRestyleCap] = useState(currentPreset)
  const [restyleCam, setRestyleCam] = useState<string>(currentCamera ?? 'cut')
  useEffect(() => opened('review'), [])
  const styleChanged = restyleCap !== currentPreset || restyleCam !== currentCamera

  useEffect(() => {
    setRestyleCap(currentPreset)
    setRestyleCam(currentCamera ?? 'cut')
  }, [results.job_id, currentPreset, currentCamera])

  useEffect(() => {
    if (first != null) {
      const byOut = outputs.findIndex((o) => o.clip === first)
      if (byOut >= 0) {
        setSelected(byOut)
        return
      }
      if (clips[first]) {
        setSelected(first)
        return
      }
    }
    setSelected(initialSelected < clips.length ? initialSelected : 0)
  }, [first, initialSelected, results.job_id, clips.length, outputs])

  useEffect(() => {
    if (!isTauriRuntime()) return
    void api.igStatus().then(setIg).catch(() => {})
  }, [])

  const clip = clips[selected]
  const output = outputs.find((o) => o.clip === selected) ?? outputs[selected]

  async function linkPost() {
    if (!linkUrl.trim() || !isTauriRuntime()) return
    setLinking(true)
    setLinkMsg(null)
    try {
      const res = await api.igLink(results.job_id, selected, linkUrl.trim(), 'manual')
      setLinkMsg(res.ok ? 'Linked to Instagram post.' : 'Could not link.')
      if (res.ok) setLinkUrl('')
    } catch (e) {
      setLinkMsg(String(e))
    } finally {
      setLinking(false)
    }
  }

  if (!clip) {
    return (
      <div className="ed-view">
        <header className="ed-topbar">
          <button type="button" className="ed-btn ed-btn-sm" onClick={onBack}>
            &larr; {backTo === 'clips' ? 'Clips' : 'Studio'}
          </button>
          <span style={{ fontSize: 13, color: 'var(--dim)' }}>
            {jobName({ title: results.ingest?.title ?? null, source: results.ingest?.media_path })}
          </span>
        </header>
        <div className="editor-loading">No clips found in this job.</div>
      </div>
    )
  }

  const clipDur = Math.max(0, clip.end - clip.start)
  const researchBasis = clip.research_basis ?? output?.research_basis ?? null
  const basisRefs = safeReferences(researchBasis?.references)

  function fmtViews(v?: number | null): string | null {
    if (v == null || !Number.isFinite(v)) return null
    if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(1)}M views`
    if (v >= 1_000) return `${Math.round(v / 1_000)}K views`
    return `${v} views`
  }

  const researchBasisBox =
    researchBasis && basisRefs.length > 0 ? (
      <section className="sr-basis" data-research-basis="true" aria-label="Research references">
        <div className="sr-basis-head">
          <span className="sr-basis-title">Based on live research</span>
          <span className="sr-basis-meta">
            {basisRefs.length} {basisRefs.length === 1 ? 'video' : 'videos'}
          </span>
        </div>
        {((researchBasis.reasons && researchBasis.reasons.length > 0) || researchBasis.summary) && (
          <div className="sr-basis-why">
            {researchBasis.reasons && researchBasis.reasons.length > 0
              ? researchBasis.reasons.join(' · ')
              : researchBasis.summary}
          </div>
        )}
        <ul className="sr-refs">
          {basisRefs.map((ref) => {
            const label =
              ref.caption && ref.caption.trim()
                ? ref.caption.trim().slice(0, 90)
                : ref.author
                  ? `${ref.author} on ${ref.platform}`
                  : `${ref.platform} video`
            const stats = [ref.platform, ref.author ? `@${ref.author.replace(/^@/, '')}` : null, fmtViews(ref.views)]
              .filter(Boolean)
              .join(' · ')
            return (
              <li key={ref.id} className="sr-ref">
                <a
                  href={ref.url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="sr-ref-link"
                  onClick={(e) => {
                    if (isTauriRuntime()) {
                      e.preventDefault()
                      void openUrl(ref.url)
                    }
                  }}
                >
                  {label}
                </a>
                <span className="sr-ref-stat">{stats}</span>
              </li>
            )
          })}
        </ul>
      </section>
    ) : null

  const clipStrip = (
    <div className="ed-clip-strip" aria-label="Clips in job">
      {clips.map((c, idx) => (
        <button
          key={idx}
          type="button"
          className={`ed-chip ${idx === selected ? 'ed-chip-on' : ''}`}
          style={{ height: 28 }}
          onClick={() => {
            setSelected(idx)
            setLinkMsg(null)
          }}
        >
          Clip {idx + 1} ({Math.round(c.score)})
        </button>
      ))}
    </div>
  )

  const extraButtons = (
    <>
      <button
        type="button"
        className={`ed-score-toggle ${showScore ? 'ed-score-toggle-open' : ''}`}
        aria-expanded={showScore}
        title={showScore ? 'Hide score breakdown' : 'Show score breakdown'}
        onClick={() => setShowScore((s) => !s)}
      >
        <span>Score</span>
        <strong>{Math.round(clip.score)}</strong>
        <svg
          width="14"
          height="14"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="2"
          aria-hidden="true"
          style={{ transform: showScore ? 'rotate(180deg)' : undefined }}
        >
          <path d="M6 9l6 6 6-6" />
        </svg>
      </button>

    </>
  )

  const scoreDrawer = showScore ? (
    <section className="ed-score-drawer" aria-label="Clip score details">
      <div>
        <h2 className="ed-heading">Score</h2>
        <div style={{ fontFamily: 'var(--display)', fontSize: 34, color: 'var(--amber)' }}>
          {Math.round(clip.score)}
          <span style={{ fontSize: 14, color: 'var(--dim)' }}>/100</span>
        </div>
        <div className="ed-num" style={{ fontSize: 12, color: 'var(--dim)' }}>
          {clip.best_platform} · {Math.round(clipDur)}s
          {results.score?.cost_micros != null ? ` · ${dollars(results.score.cost_micros)}` : ''}
        </div>
        {clip.summary && (
          <p style={{ marginTop: 8, fontSize: 12, color: 'var(--text)', maxWidth: 260 }}>
            {clip.summary}
          </p>
        )}
      </div>

      <div className="ed-field">
        <h2 className="ed-heading">Breakdown</h2>
        {Object.entries(clip.subscores ?? {}).map(([k, v]) => (
          <div key={k} className="ed-row" style={{ justifyContent: 'space-between', fontSize: 12 }}>
            <span style={{ color: 'var(--dim)' }}>{k}</span>
            <span className="ed-num">{Math.round(v)}</span>
          </div>
        ))}
        {Object.keys(clip.platform_scores ?? {}).length > 0 && (
          <div className="ed-row" style={{ paddingTop: 6, borderTop: '1px solid var(--line)' }}>
            {Object.entries(clip.platform_scores).map(([p, v]) => (
              <span key={p} className="ed-num" style={{ fontSize: 12, color: 'var(--dim)' }}>
                {p}: {Math.round(v)}
              </span>
            ))}
          </div>
        )}
      </div>

      <div className="ed-field">
        {clip.music && (
          <>
            <h2 className="ed-heading">Music brief</h2>
            <div style={{ fontSize: 12 }}>
              {clip.music.genre} · {clip.music.mood} · {clip.music.bpm_range} bpm
            </div>
            <div className="music-theme">{clip.music.theme}</div>
          </>
        )}

        <div className="ed-field" style={{ paddingTop: 8, borderTop: '1px solid var(--line)' }}>
          <h2 className="ed-heading">Restyle all {clips.length} clips in job</h2>
          <div className="ed-row">
            <select
              aria-label="Restyle caption preset"
              className="ed-select"
              style={{ height: 28, fontSize: 12 }}
              value={restyleCap}
              onChange={(e) => setRestyleCap(e.target.value)}
            >
              {ENGINE_CAPTION_PRESETS.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.label}
                </option>
              ))}
            </select>
            <select
              aria-label="Restyle camera mode"
              className="ed-select"
              style={{ height: 28, fontSize: 12 }}
              value={restyleCam}
              onChange={(e) => setRestyleCam(e.target.value)}
            >
              {ENGINE_CAMERA_MODES.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.label}
                </option>
              ))}
            </select>
            <button
              type="button"
              className="ed-btn ed-btn-sm"
              disabled={!styleChanged}
              title={`Renders all ${clips.length} clips again with this style; scores and cuts stay.`}
              onClick={() => onRestyle(restyleCap, restyleCam, selected)}
            >
              Restyle all {clips.length} clips
            </button>
          </div>
        </div>

        {ig?.connected && (
          <div className="ed-row" style={{ marginTop: 6 }}>
            <input
              type="text"
              className="ed-input"
              style={{ height: 30, flex: 1 }}
              placeholder="Link posted Instagram media id..."
              value={linkUrl}
              onChange={(e) => setLinkUrl(e.target.value)}
            />
            <button
              type="button"
              className="ed-btn ed-btn-sm"
              disabled={linking || !linkUrl.trim()}
              onClick={() => void linkPost()}
            >
              Link
            </button>
            {linkMsg && <span style={{ fontSize: 11, color: 'var(--dim)' }}>{linkMsg}</span>}
          </div>
        )}
      </div>
    </section>
  ) : null

  return (
    <>
      <ClipEditor
        jobId={results.job_id}
        clipIndex={selected}
        clipNumber={selected + 1}
        clipCount={clips.length}
        clipId={
          clipId && (first == null ? selected === initialSelected : (output?.clip ?? selected) === first)
            ? clipId
            : undefined
        }
        clipTitle={clip.summary || results.ingest?.title || `Clip ${selected + 1}`}
        renderedPath={output?.path ?? null}
        topBarLeft={clipStrip}
        topBarExtra={extraButtons}
        belowTopBar={
          output?.headline_missing || researchBasisBox || scoreDrawer ? (
            <>
              {output?.headline_missing && (
                <p
                  data-headline-missing="true"
                  style={{
                    margin: '6px 14px 0',
                    fontSize: 12,
                    color: 'var(--dim)',
                  }}
                >
                  No headline generated for this clip.
                </p>
              )}
              {researchBasisBox}
              {scoreDrawer}
            </>
          ) : null
        }
        onClose={onBack}
        onRendered={() => {}}
      />


    </>
  )
}
