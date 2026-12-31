import { useState } from 'react'
import { Sheet } from '../desk/ui'
import { AccBtn as Btn } from './AccBtn'
import { formatHandle } from './bridge'
import type { Account } from './bridge'
import { PlatformMark, platformLabel } from './PlatformMark'

/**
 * First-time posting confirmation (AU4, UX6):
 * Names every ready account with checkboxes pre-ticked so one confirmation
 * can turn posting on and start the bot in a single step.
 */
export function PostingConfirmDialog({
  accounts,
  busy,
  error,
  mode = 'turn-on',
  onConfirm,
  onClose
}: {
  accounts: Account[]
  busy: boolean
  error?: string | null
  mode?: 'turn-on' | 'start-bot'
  onConfirm: (selectedIds: string[]) => void
  onClose: () => void
}) {
  const [selected, setSelected] = useState<string[]>(() => {
    // A paused account stays paused unless its box is ticked; when all are paused, the start is for them.
    const running = accounts.filter((a) => a.active)
    return (mode === 'start-bot' && running.length > 0 ? running : accounts).map((a) => a.id)
  })

  const toggle = (id: string) => {
    setSelected((cur) => (cur.includes(id) ? cur.filter((x) => x !== id) : [...cur, id]))
  }

  const isStart = mode === 'start-bot'
  const title = isStart ? 'Start posting bot' : 'Turn posting on'
  const lead = isStart
    ? accounts.length === 1
      ? 'Turn posting on and start the bot for this account:'
      : 'Turn posting on and start the bot for the checked accounts:'
    : accounts.length === 1
      ? 'The bot will post to this account when running:'
      : 'The bot will post to these accounts when running:'
  const confirmLabel = isStart ? 'Turn posting on & start' : 'Turn posting on'

  return (
    <Sheet title={title} onClose={onClose}>
      {(close) => (
        <>
          <div className="dk-dialog-head">
            <h2>{title}</h2>
            <Btn icon="close" onClick={close} aria-label="Close" />
          </div>
          <p className="acc-dialog-lead">{lead}</p>
          <ul className="acc-confirm-list">
            {accounts.map((a) => {
              const checked = selected.includes(a.id)
              return (
                <li key={a.id}>
                  <label className="ux-confirm-check">
                    <input
                      type="checkbox"
                      checked={checked}
                      disabled={busy}
                      onChange={() => toggle(a.id)}
                    />
                    <PlatformMark platform={a.platform} />
                    <span className="acc-confirm-plat">{platformLabel(a.platform)}</span>
                    <strong>{formatHandle(a.platform, a.handle)}</strong>
                    {!a.active && <span className="acc-confirm-plat">paused</span>}
                  </label>
                </li>
              )
            })}
          </ul>
          {error && <p role="alert">{error}</p>}
          <div className="dk-acts">
            <Btn main disabled={busy || selected.length === 0} onClick={() => onConfirm(selected)}>
              {confirmLabel}
            </Btn>
            <Btn disabled={busy} onClick={close}>
              Cancel
            </Btn>
          </div>
        </>
      )}
    </Sheet>
  )
}
