import { Sheet } from '../desk/ui'
import { AccBtn as Btn } from './AccBtn'
import { formatHandle } from './bridge'
import type { Account } from './bridge'
import { PlatformMark, platformLabel } from './PlatformMark'

/**
 * First-time posting confirmation (AU4): names every account the bot will post to
 * before posting is enabled for the first time.
 */
export function PostingConfirmDialog({
  accounts,
  busy,
  onConfirm,
  onClose
}: {
  accounts: Account[]
  busy: boolean
  onConfirm: () => void
  onClose: () => void
}) {
  return (
    <Sheet title="Turn posting on" onClose={onClose}>
      {(close) => (
        <>
          <div className="dk-dialog-head">
            <h2>Turn posting on</h2>
            <Btn icon="close" onClick={close} aria-label="Close" />
          </div>
          <p className="acc-dialog-lead">
            {accounts.length === 1
              ? 'The bot will post to this account when running:'
              : 'The bot will post to these accounts when running:'}
          </p>
          <ul className="acc-confirm-list">
            {accounts.map((a) => (
              <li key={a.id}>
                <PlatformMark platform={a.platform} />
                <span className="acc-confirm-plat">{platformLabel(a.platform)}</span>
                <strong>{formatHandle(a.platform, a.handle)}</strong>
              </li>
            ))}
          </ul>
          <div className="dk-acts">
            <Btn main disabled={busy} onClick={onConfirm}>
              Turn posting on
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
