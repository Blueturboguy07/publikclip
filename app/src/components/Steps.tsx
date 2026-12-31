import { openUrl } from '@tauri-apps/plugin-opener'
import { isTauriRuntime } from '../editor/bridge'
import type { StageProgress } from '../types'
import { PublikNotice } from './PublikNotice'
import { deriveFourSteps, type StepState } from './researchSteps'
import './research.css'

export interface StepsProps {
  stages: Record<string, StageProgress>
  running: boolean
  error: string | null
  failedStage?: string | null
  meta?: string | null
  heading?: string
  onUsePublik?: () => void
  switchingPublik?: boolean
}

const MARK: Record<StepState, string> = {
  waiting: '·',
  running: '>',
  done: '✓',
  skipped: '-',
  failed: '!'
}

const BADGE: Record<StepState, string> = {
  waiting: 'Waiting',
  running: 'Running',
  done: 'Done',
  skipped: 'Skipped',
  failed: 'Failed'
}

function openExternal(url: string) {
  if (isTauriRuntime()) void openUrl(url)
  else window.open(url, '_blank', 'noopener,noreferrer')
}

export default function Steps({
  stages,
  running,
  error,
  failedStage = null,
  meta = null,
  heading,
  onUsePublik,
  switchingPublik = false
}: StepsProps) {
  const steps = deriveFourSteps({ stages, running, error, failedStage })
  const prepNote =
    running && !stages.research && (stages.asr?.message || stages.ingest?.message)
      ? stages.asr
        ? 'Transcribing speech...'
        : 'Reading video...'
      : null

  return (
    <section className="sr-panel" aria-label="Progress">
      <div className="sr-head">
        <span className="sr-heading">{heading ?? (running ? 'Making clips' : 'Last run')}</span>
        <span className="sr-meta">
          {[prepNote, meta].filter(Boolean).map((s) => s!.replace(/\.\s*$/, '')).join(' · ')}
        </span>
      </div>

      <ol className="sr-list">
        {steps.map((step) => {
          const cssState = step.state === 'waiting' ? 'pending' : step.state
          return (
            <li
              key={step.id}
              className="sr-row"
              data-step={step.id}
              data-state={cssState}
              data-step-state={step.state}
            >
              <span className="sr-mark" aria-hidden="true">
                {MARK[step.state]}
              </span>
              <div className="sr-body">
                <span className="sr-label">{step.label}</span>
                {step.detail && step.detail.trim().toLowerCase() !== BADGE[step.state].toLowerCase() && <span className="sr-detail">{step.detail}</span>}
              </div>
              <span className="sr-badge">{BADGE[step.state]}</span>

              {step.showOwnEngineNotice && onUsePublik && (
                <div className="sr-extra">
                  <PublikNotice
                    where="step"
                    busy={switchingPublik}
                    onUse={onUsePublik}
                  />
                </div>
              )}

              {step.topUpUrl && (
                <div className="sr-extra">
                  <div className="sr-actions">
                    <button
                      type="button"
                      className="sr-btn sr-btn-primary"
                      onClick={() => openExternal(step.topUpUrl!)}
                    >
                      Add credit
                    </button>
                  </div>
                </div>
              )}

              {step.summary && step.state === 'done' && (
                <div className="sr-extra">
                  <div className="sr-brief">
                    <span className="sr-brief-summary">{step.summary}</span>
                    {step.refCount != null && step.refCount > 0 && (
                      <div className="sr-brief-facts">
                        <span>{step.refCount} live videos checked</span>
                      </div>
                    )}
                  </div>
                </div>
              )}
            </li>
          )
        })}
      </ol>
    </section>
  )
}
