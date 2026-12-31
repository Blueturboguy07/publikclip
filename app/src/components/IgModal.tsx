import { useEffect, useState } from 'react'
import { invoke } from '@tauri-apps/api/core'

/**
 * Meta API (Advanced): connects your own Meta app to compare clip scores
 * against real Instagram Reels views.
 */

interface Props {
  onClose: () => void
}

const STEPS: [string, string][] = [
  ['Switch to Creator or Business', 'Instagram Settings -> Account type -> Creator or Business.'],
  ['Create a Meta app', 'developers.facebook.com -> Create App -> Business.'],
  ['Add Instagram Business Login', 'On the app dashboard, set up Instagram API login.'],
  ['Add callback URL', 'In Business login settings, add http://localhost:8137/callback.'],
  ['Paste App ID and Secret', 'Copy both from Instagram -> API setup into the fields below.'],
  ['Click Connect to approve', 'Approve in your browser. Development Mode is all you need.']
]

export default function IgModal({ onClose }: Props) {
  const [status, setStatus] = useState<{ connected: boolean; username?: string } | null>(null)
  const [appId, setAppId] = useState('')
  const [secret, setSecret] = useState('')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<string | null>(null)

  useEffect(() => {
    invoke<{ connected: boolean; username?: string }>('ig_status').then(setStatus).catch(() => undefined)
  }, [])

  async function connect() {
    setBusy(true)
    const appSecret = secret
    setSecret('')
    setMessage('Finish approval in your browser...')
    try {
      const result = await invoke<string>('ig_connect', { appId, appSecret })
      setMessage(result)
      const s = await invoke<{ connected: boolean; username?: string }>('ig_status')
      setStatus(s)
    } catch {
      setMessage('Could not connect to Instagram. Check your Meta app details and try again.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="modal-scrim" onClick={onClose}>
      <div className="modal ig-modal" onClick={(e) => e.stopPropagation()}>
        <header className="modal-head">
          <p className="audit-kicker">Meta API (Advanced)</p>
          <button className="btn-ghost" onClick={onClose}>Close</button>
        </header>

        {status?.connected ? (
          <div className="ig-connected">
            <span className="led led-on" />
            <div>
              <p className="ig-user">Connected as @{status.username}</p>
              <p className="ig-hint">
                Connected. Posted Reels sync views into Score check automatically.
              </p>
            </div>
          </div>
        ) : (
          <>
            <p className="ig-intro">
              Optional: links your Meta app to compare scores with real Reels views.
            </p>
            <ol className="ig-steps">
              {STEPS.map(([title, body], i) => (
                <li key={i} style={{ animationDelay: `${i * 45}ms` }}>
                  <span className="ig-step-num mono">{String(i + 1).padStart(2, '0')}</span>
                  <div>
                    <p className="ig-step-title">{title}</p>
                    <p className="ig-step-body">{body}</p>
                  </div>
                </li>
              ))}
            </ol>
            <div className="ig-form">
              <input
                placeholder="Instagram App ID"
                value={appId}
                onChange={(e) => setAppId(e.target.value)}
                className="mono"
              />
              <input
                placeholder="App Secret"
                type="password"
                value={secret}
                onChange={(e) => setSecret(e.target.value)}
                className="mono"
              />
              <button
                className="btn-primary"
                onClick={connect}
                disabled={busy || !appId.trim() || !secret.trim()}
              >
                {busy ? 'Waiting for browser...' : 'Connect'}
              </button>
            </div>
          </>
        )}
        {message && <p className="ig-message mono">{message}</p>}
      </div>
    </div>
  )
}
