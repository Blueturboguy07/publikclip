import { useState } from 'react'
import { Sheet } from '../desk/ui'
import { AccBtn as Btn } from './AccBtn'
import { formatHandle } from './bridge'
import type { Account } from './bridge'
import { PlatformMark, platformLabel } from './PlatformMark'

/** Confirmation dialog before disconnecting an account (AU3). */
export function DisconnectDialog({
  account,
  busy,
  onConfirm,
  onClose
}: {
  account: Account
  busy: boolean
  onConfirm: (purge: boolean) => void
  onClose: () => void
}) {
  const [purge, setPurge] = useState(false)
  const label = formatHandle(account.platform, account.handle)
  const title = `Disconnect ${label}`
  return (
    <Sheet title={title} onClose={onClose}>
      {(close) => (
        <>
          <div className="dk-dialog-head">
            <h2>{title}</h2>
            <Btn icon="close" onClick={close} aria-label="Close" />
          </div>
          <div className="acc-confirm-one">
            <PlatformMark platform={account.platform} />
            <span>
              {platformLabel(account.platform)}: <strong>{label}</strong>
            </span>
          </div>
          <p className="acc-dialog-lead">
            Removes this account from publikclip. Videos already posted stay on {platformLabel(account.platform)}.
          </p>
          <p className="acc-note">The saved browser sign-in stays on this computer.</p>
          <label className="acc-check">
            <input type="checkbox" checked={purge} onChange={(e) => setPurge(e.target.checked)} />
            <span>Also delete the saved sign-in on this computer</span>
          </label>
          <div className="dk-acts">
            <Btn className="acc-btn-danger" disabled={busy} onClick={() => onConfirm(purge)}>
              Disconnect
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
