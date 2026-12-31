import './research.css'

export type PublikNoticeWhere = 'onboarding' | 'engine' | 'step'

export interface PublikNoticeProps {
  where: PublikNoticeWhere
  onUse: () => void
  busy?: boolean
  className?: string
}

const SHARED_PITCH = 'Publik API adds live Instagram & TikTok research and ready AI. No key needed.'

const COPY: Record<PublikNoticeWhere, { title: string; text: string; action: string }> = {
  onboarding: {
    title: 'Publik API',
    text: SHARED_PITCH,
    action: 'Use Publik API'
  },
  engine: {
    title: 'Your own AI skips live research',
    text: SHARED_PITCH,
    action: 'Use Publik API'
  },
  step: {
    title: 'Research skipped',
    text: SHARED_PITCH,
    action: 'Switch to Publik API'
  }
}

export function PublikNotice({ where, onUse, busy = false, className }: PublikNoticeProps) {
  const copy = COPY[where]
  const cls = ['pn-bar', where === 'step' ? 'pn-bar-step' : '', className ?? ''].filter(Boolean).join(' ')
  return (
    <div className={cls} data-publik-notice={where}>
      <div className="pn-copy">
        <strong className="pn-title">{copy.title}</strong>
        <span className="pn-text">{copy.text}</span>
      </div>
      <button type="button" className="pn-btn" onClick={onUse} disabled={busy}>
        {busy ? 'Switching...' : copy.action}
      </button>
    </div>
  )
}

export default PublikNotice
