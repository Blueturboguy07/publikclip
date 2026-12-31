import type { ResearchBriefRef, StageProgress } from '../types'

export type StepId = 'research' | 'moments' | 'editing' | 'finishing'
export type StepState = 'waiting' | 'running' | 'done' | 'skipped' | 'failed'

export interface VisibleStep {
  id: StepId
  label: string
  state: StepState
  detail: string
  reason?: string
  topUpUrl?: string | null
  showOwnEngineNotice?: boolean
  summary?: string
  refCount?: number
}

export interface StepInput {
  stages: Record<string, StageProgress>
  running: boolean
  error: string | null
  failedStage?: string | null
}

/** SR6: only https URLs with a valid hostname are safe reference link targets. */
export function isSafeHttpsUrl(raw: unknown): raw is string {
  if (typeof raw !== 'string') return false
  const trimmed = raw.trim()
  if (!trimmed || /\s/.test(trimmed)) return false
  try {
    const parsed = new URL(trimmed)
    return parsed.protocol === 'https:' && parsed.hostname.includes('.')
  } catch {
    return false
  }
}

export function safeTopUpUrl(raw: unknown): string | null {
  if (typeof raw !== 'string') return null
  const trimmed = raw.trim()
  if (!trimmed || /\s/.test(trimmed)) return null
  try {
    const parsed = new URL(trimmed)
    if (parsed.protocol === 'https:' && parsed.hostname) return trimmed
    if (parsed.protocol === 'http:' && (parsed.hostname === '127.0.0.1' || parsed.hostname === 'localhost')) {
      return trimmed
    }
    return null
  } catch {
    return null
  }
}

export function safeReferences(refs: readonly ResearchBriefRef[] | null | undefined): ResearchBriefRef[] {
  if (!Array.isArray(refs)) return []
  return refs.filter((r) => r && isSafeHttpsUrl(r.url))
}

const MOMENT_STAGES = ['diarize', 'events', 'candidates', 'score'] as const
const EDIT_STAGES = ['autoclip', 'camera'] as const

function latestPresent(stages: Record<string, StageProgress>, keys: readonly string[]): StageProgress | null {
  for (let i = keys.length - 1; i >= 0; i--) {
    const st = stages[keys[i]]
    if (st) return st
  }
  return null
}

function skipPlainReason(st: StageProgress): string {
  switch (st.reason) {
    case 'own_engine':
      return 'Research needs Publik API'
    case 'no_credit':
      return 'Not enough Publik credit for research. Continuing without it.'
    case 'not_deployed':
      return 'Research is not available yet. Continuing without it.'
    case 'service_unavailable':
    case 'server_error':
      return 'Research service is temporarily unavailable. Continuing without it.'
    case 'timeout':
      return 'Research took too long. Continuing without it.'
    case 'network_error':
      return 'Research could not connect.'
    case 'not_enough_evidence':
      return 'Not enough recent videos on this topic. Continuing without it.'
    case 'no_credential':
      return 'Publik API not signed in. Continuing without research.'
    case 'auth_error':
      return 'Publik API sign-in needs attention. Continuing without research.'
    default:
      return st.message || 'Research skipped. Continuing without it.'
  }
}

/**
 * Derive the four visible steps (SR4) strictly from real progress events.
 * Never marks a step as done unless its real progress events completed.
 */
export function deriveFourSteps({ stages, running, error, failedStage = null }: StepInput): VisibleStep[] {
  const rs = stages.research

  // 1. Researching what works
  let researchStep: VisibleStep
  if (!rs) {
    if (!running && error && failedStage === 'research') {
      researchStep = {
        id: 'research',
        label: 'Researching what works',
        state: 'failed',
        detail: 'Research could not finish.'
      }
    } else {
      researchStep = {
        id: 'research',
        label: 'Researching what works',
        state: 'waiting',
        detail: 'Waiting'
      }
    }
  } else {
    const rawStatus = (rs.status || '').toLowerCase()
    const isSkipped =
      // The reported state wins: a run that says it failed is shown as failed, whatever its reason (SR4).
      rawStatus !== 'failed' &&
      (rawStatus === 'skipped' ||
      rawStatus === 'not_enough_evidence' ||
      rs.reason === 'own_engine' ||
      rs.reason === 'no_credit' ||
      rs.reason === 'not_deployed' ||
      rs.reason === 'service_unavailable' ||
      rs.reason === 'server_error' ||
      rs.reason === 'timeout' ||
      rs.reason === 'not_enough_evidence' ||
      rs.reason === 'invalid_brief' ||
      rs.reason === 'no_credential' ||
      rs.reason === 'auth_error' ||
      rs.reason === 'request_error')

    if (isSkipped) {
      const is402 = rs.reason === 'no_credit' || rs.http_status === 402
      researchStep = {
        id: 'research',
        label: 'Researching what works',
        state: 'skipped',
        detail: skipPlainReason(rs),
        reason: rs.reason,
        // SR2: ONLY 402 shows the top-up link.
        topUpUrl: is402 ? safeTopUpUrl(rs.top_up_url) : null,
        showOwnEngineNotice: rs.reason === 'own_engine'
      }
    } else if (rawStatus === 'failed' || (!running && error && failedStage === 'research')) {
      researchStep = {
        id: 'research',
        label: 'Researching what works',
        state: 'failed',
        detail: rs.reason === 'network_error'
          ? skipPlainReason(rs)
          : rs.message && rs.message !== 'failed' && rs.message !== 'cached'
            ? rs.message
            : 'Research could not finish.',
        reason: rs.reason
      }
    } else if (rawStatus === 'done' || (rs.fraction >= 1 && rs.has_brief === true)) {
      researchStep = {
        id: 'research',
        label: 'Researching what works',
        state: 'done',
        detail: rs.message && rs.message !== 'done' && rs.message !== 'cached'
          ? rs.message
          : rs.ref_count
            ? `Researched ${rs.ref_count} videos`
            : 'Done',
        summary: rs.summary,
        refCount: rs.ref_count
      }
    } else {
      researchStep = {
        id: 'research',
        label: 'Researching what works',
        state: running ? 'running' : 'failed',
        detail: rs.message && rs.message !== 'starting' ? rs.message : running ? 'Researching what works...' : 'Stopped'
      }
    }
  }

  const hasBrief = researchStep.state === 'done' && rs?.has_brief !== false

  // 2. Finding the best moments (diarize, events, candidates, score)
  const momentFailed = !running && !!error && !!failedStage && (MOMENT_STAGES as readonly string[]).includes(failedStage)
  const momentScore = stages.score
  const momentLatest = latestPresent(stages, MOMENT_STAGES)
  let momentsState: StepState = 'waiting'
  let momentsDetail = 'Waiting'
  if (momentFailed) {
    momentsState = 'failed'
    momentsDetail = 'Stopped here'
  } else if (momentScore && momentScore.fraction >= 1) {
    momentsState = 'done'
    momentsDetail = 'Done'
  } else if (momentLatest) {
    momentsState = running ? 'running' : 'failed'
    momentsDetail = momentLatest.message && momentLatest.message !== 'starting'
      ? momentLatest.message
      : running
        ? 'Finding the best moments...'
        : 'Stopped'
  }

  // 3. Editing from the research (or "Editing" when there was no brief)
  const editFailed = !running && !!error && !!failedStage && (EDIT_STAGES as readonly string[]).includes(failedStage)
  const editCamera = stages.camera
  const editLatest = latestPresent(stages, EDIT_STAGES)
  let editState: StepState = 'waiting'
  let editDetail = 'Waiting'
  if (editFailed) {
    editState = 'failed'
    editDetail = 'Stopped here'
  } else if (editCamera && editCamera.fraction >= 1) {
    editState = 'done'
    editDetail = 'Done'
  } else if (editLatest) {
    editState = running ? 'running' : 'failed'
    editDetail = editLatest.message && editLatest.message !== 'starting'
      ? editLatest.message
      : running
        ? hasBrief
          ? 'Editing from the research...'
          : 'Editing...'
        : 'Stopped'
  }

  // 4. Finishing (render)
  const finFailed = !running && !!error && failedStage === 'render'
  const finRender = stages.render
  let finState: StepState = 'waiting'
  let finDetail = 'Waiting'
  if (finFailed) {
    finState = 'failed'
    finDetail = 'Stopped here'
  } else if (finRender && finRender.fraction >= 1) {
    finState = 'done'
    finDetail = 'Done'
  } else if (finRender) {
    finState = running ? 'running' : 'failed'
    finDetail = finRender.message && finRender.message !== 'starting'
      ? finRender.message
      : running
        ? 'Finishing clips...'
        : 'Stopped'
  }

  return [
    researchStep,
    {
      id: 'moments',
      label: 'Finding the best moments',
      state: momentsState,
      detail: momentsDetail
    },
    {
      id: 'editing',
      label: hasBrief ? 'Editing from the research' : 'Editing',
      state: editState,
      detail: editDetail
    },
    {
      id: 'finishing',
      label: 'Finishing',
      state: finState,
      detail: finDetail
    }
  ]
}
