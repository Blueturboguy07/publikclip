import type { ButtonHTMLAttributes, ReactNode } from 'react'
import { Icon } from '../desk/ui'
import type { IconName } from '../desk/ui'

export interface AccBtnProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  icon?: IconName
  main?: boolean
  ghost?: boolean
  danger?: boolean
}

function inferIcon(children: ReactNode, ariaLabel?: string): IconName | undefined {
  const raw = (typeof children === 'string' ? children : ariaLabel ?? '').trim().toLowerCase()
  if (!raw) return undefined
  if (raw.includes('start') || raw.includes('resume') || raw.includes('turn posting on')) return 'play'
  if (raw.includes('pause')) return 'pause'
  if (raw === 'stop' || raw.startsWith('stop ')) return 'stop'
  if (raw.includes('connect') || raw.includes('sign in') || raw.includes('switch')) return 'plug'
  if (raw.includes('limit') || raw.includes('setting')) return 'sliders'
  if (raw.includes('other computer') || raw.includes('remote')) return 'globe'
  if (raw.includes('chat') || raw.includes('send')) return 'send'
  if (raw.includes('pick') || raw.includes('choose') || raw.includes('file')) return 'folder'
  if (raw.includes('clip')) return 'cut'
  if (raw.includes('read') || raw.includes('view') || raw.includes('what is sent')) return 'eye'
  if (raw.includes('refresh') || raw.includes('retry') || raw.includes('try again') || raw.includes('recheck')) return 'refresh'
  if (raw.includes('delete') || raw.includes('disconnect') || raw.includes('remove') || raw.includes('free up')) return 'trash'
  if (raw.includes('save') || raw.includes('done') || raw.includes('confirm') || raw.includes('ok')) return 'check'
  if (raw.includes('close') || raw.includes('cancel') || raw.includes('skip')) return 'close'
  if (raw.includes('copy')) return 'copy'
  if (raw.includes('open') || raw.includes('download') || raw.includes('get key')) return 'open'
  if (raw.includes('no account') || raw.includes('guide') || raw.includes('help') || raw.includes('agent')) return 'sparkles'
  if (raw.includes('own ai') || raw.includes('key')) return 'key'
  return 'arrowRight'
}

export function AccBtn({ icon, main, ghost, danger, children, className, ...rest }: AccBtnProps) {
  const glyph = icon ?? inferIcon(children, rest['aria-label'])
  const tier = main ? ' dk-btn-main' : danger ? ' dk-btn-danger' : ghost ? ' dk-btn-ghost' : ''
  return (
    <button
      type="button"
      title={children ? rest.title : (rest.title ?? rest['aria-label'])}
      {...rest}
      className={`dk-btn${tier}${children ? '' : ' dk-btn-icon'}${className ? ` ${className}` : ''}`}
    >
      {glyph && <Icon name={glyph} />}
      {children}
    </button>
  )
}
