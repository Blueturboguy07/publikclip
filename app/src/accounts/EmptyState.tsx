import { AccBtn as Btn } from './AccBtn'
import type { IconName } from '../desk/ui'
import './accounts.css'

/**
 * Empty state for a new user on Home, Campaigns, and Research (AU9):
 * strictly one line and one button, never zeros that look like results.
 */
export function EmptyState({
  line,
  action,
  icon,
  onAction
}: {
  line: string
  action: string
  icon?: IconName
  onAction: () => void
}) {
  return (
    <section className="acc-empty" aria-label="Get started">
      <p className="acc-empty-line">{line}</p>
      <Btn icon={icon} main onClick={onAction}>
        {action}
      </Btn>
    </section>
  )
}
