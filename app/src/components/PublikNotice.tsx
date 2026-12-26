import './research.css'

export type PublikNoticeWhere = 'onboarding' | 'engine' | 'step'

export interface PublikNoticeProps {
  where: PublikNoticeWhere
  onUse: () => void
  busy?: boolean
  className?: string
}

const COPY: Record<PublikNoticeWhere, { title: string; text: string; action: string }> = {
  onboarding: {
    title: 'Publik API',
    text: 'Runs a research pass using live Instagram and TikTok numbers before your clips are cut, with AI ready and no key to set up.',
    action: 'Use Publik API'
  },
  engine: {
    title: 'No research pass with your own key or agent',
    text: 'Publik API adds the research pass using live Instagram and TikTok numbers, plus AI with no key to set up.',
    action: 'Use Publik API'
  },
  step: {
    title: 'Research skipped',
    text: 'Your own key or agent does not run the research pass. Publik API checks live Instagram and TikTok numbers first, with no key to set up.',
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
