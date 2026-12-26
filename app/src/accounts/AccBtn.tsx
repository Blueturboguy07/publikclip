import type { ButtonHTMLAttributes } from 'react'
import { Icon } from '../desk/ui'
import type { IconName } from '../desk/ui'

export interface AccBtnProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  icon?: IconName
  main?: boolean
}

export function AccBtn({ icon, main, children, className, ...rest }: AccBtnProps) {
  return (
    <button
      type="button"
      title={children ? undefined : rest['aria-label']}
      {...rest}
      className={`dk-btn${main ? ' dk-btn-main' : ''}${children ? '' : ' dk-btn-icon'}${className ? ` ${className}` : ''}`}
    >
      {icon && <Icon name={icon} />}
      {children}
    </button>
  )
}
