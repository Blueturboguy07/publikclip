import { useState } from 'react'
import { Sheet } from '../desk/ui'
import { AccBtn as Btn } from './AccBtn'
import type { OtherComputerSource } from './bridge'

export function OtherComputerDialog({
  current,
  busy,
  error,
  onSave,
  onClear,
  onClose
}: {
  current: OtherComputerSource | null
  busy: boolean
  error: string | null
  onSave: (input: { kind: 'git' | 'folder'; name: string; url?: string; branch?: string; path?: string }) => Promise<void>
  onClear: () => Promise<void>
  onClose: () => void
}) {
  const [kind, setKind] = useState<'git' | 'folder'>(current?.kind ?? 'git')
  const [name, setName] = useState(current?.name ?? 'Other computer')
  const [url, setUrl] = useState(current?.url ?? '')
  const [branch, setBranch] = useState(current?.branch ?? 'pc-status')
  const [folderPath, setFolderPath] = useState(current?.path ?? '')
  const [localError, setLocalError] = useState<string | null>(null)

  const submit = async () => {
    const cleanName = name.trim() || 'Other computer'
    if (kind === 'git') {
      if (!url.trim()) {
        setLocalError('Enter a git remote URL.')
        return
      }
      setLocalError(null)
      await onSave({
        kind: 'git',
        name: cleanName,
        url: url.trim(),
        branch: branch.trim() || 'pc-status'
      })
      return
    }
    if (!folderPath.trim()) {
      setLocalError('Enter the folder path holding status.json.')
      return
    }
    setLocalError(null)
    await onSave({
      kind: 'folder',
      name: cleanName,
      path: folderPath.trim()
    })
  }

  return (
    <Sheet title="Accounts on another computer" onClose={onClose}>
      {(close) => (
        <div className="acc-sheet">
          <div className="acc-sheet-head">
            <h2>Accounts on another computer</h2>
            <Btn onClick={close} aria-label="Close">
              Close
            </Btn>
          </div>
          <div className="acc-oc-form">
            <p className="acc-connect-hint">
              Read status.json from another computer without signing in here. Accounts show as read-only.
            </p>

            <div className="acc-oc-tabs" role="tablist" aria-label="Status source">
              <button
                type="button"
                role="tab"
                aria-selected={kind === 'git'}
                className={kind === 'git' ? 'acc-oc-tab active' : 'acc-oc-tab'}
                onClick={() => {
                  setKind('git')
                  setLocalError(null)
                }}
              >
                Git remote
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={kind === 'folder'}
                className={kind === 'folder' ? 'acc-oc-tab active' : 'acc-oc-tab'}
                onClick={() => {
                  setKind('folder')
                  setLocalError(null)
                }}
              >
                Synced folder
              </button>
            </div>

            <label className="acc-oc-field">
              <span>Computer name</span>
              <input
                type="text"
                value={name}
                maxLength={60}
                placeholder="Windows PC"
                onChange={(e) => setName(e.target.value)}
              />
            </label>

            {kind === 'git' ? (
              <>
                <label className="acc-oc-field">
                  <span>Git remote URL</span>
                  <input
                    type="text"
                    value={url}
                    maxLength={500}
                    placeholder="https://github.com/user/private-status-repo.git"
                    onChange={(e) => setUrl(e.target.value)}
                  />
                </label>
                <label className="acc-oc-field">
                  <span>Branch</span>
                  <input
                    type="text"
                    value={branch}
                    maxLength={120}
                    placeholder="pc-status"
                    onChange={(e) => setBranch(e.target.value)}
                  />
                </label>
              </>
            ) : (
              <label className="acc-oc-field">
                <span>Folder path</span>
                <input
                  type="text"
                  value={folderPath}
                  maxLength={500}
                  placeholder="/path/to/synced-folder"
                  onChange={(e) => setFolderPath(e.target.value)}
                />
              </label>
            )}

            {(localError || error) && (
              <div className="acc-inline-err" role="alert">
                <span>{localError || error}</span>
              </div>
            )}

            <div className="acc-oc-acts">
              <div className="acc-connect-acts">
                <Btn main disabled={busy} onClick={() => void submit()}>
                  {busy ? 'Reading...' : 'Save and read'}
                </Btn>
                <Btn disabled={busy} onClick={close}>
                  Cancel
                </Btn>
              </div>
              {current && (
                <button
                  type="button"
                  className="acc-oc-remove"
                  disabled={busy}
                  onClick={() => void onClear()}
                >
                  Remove
                </button>
              )}
            </div>
          </div>
        </div>
      )}
    </Sheet>
  )
}
