import { useState } from 'react'
import { openLink } from '../desk/source'
import { Sheet } from '../desk/ui'
import { AccBtn as Btn } from './AccBtn'
import { DEFAULT_ACCOUNT_GUIDES } from './bridge'
import type { Platform } from './bridge'
import { BetaTag, PlatformMark, platformLabel } from './PlatformMark'

/**
 * Account creation guide (UX11):
 * Three short steps per platform with real sign-up links and what the bot does
 * with a new account (warm-up days).
 */
export function AccountGuide({
  initialPlatform = 'youtube',
  onConnectPlatform
}: {
  initialPlatform?: Platform
  onConnectPlatform?: (platform: Platform) => void
}) {
  const guides = DEFAULT_ACCOUNT_GUIDES
  const [platform, setPlatform] = useState<Platform>(initialPlatform)

  const active = guides.find((g) => g.platform === platform) ?? guides[0]

  return (
    <div className="ux-guide-box" role="region" aria-label="Account creation guide">
      <div className="ux-guide-tabs" role="tablist" aria-label="Choose platform">
        {guides.map((g) => (
          <button
            key={g.platform}
            type="button"
            role="tab"
            className="ux-engine-pill"
            aria-selected={g.platform === active.platform}
            aria-pressed={g.platform === active.platform}
            onClick={() => setPlatform(g.platform)}
          >
            <PlatformMark platform={g.platform} size={14} /> {platformLabel(g.platform)}{' '}
            <BetaTag platform={g.platform} />
          </button>
        ))}
      </div>

      <ol className="ux-guide-steps">
        {active.steps.slice(0, 3).map((step, i) => (
          <li key={i}>
            <strong>{step.title}</strong>
            <span>{step.detail}</span>
          </li>
        ))}
      </ol>

      <p className="ux-settings-note">
        <strong>New account warm-up:</strong> {active.warmup_note}
      </p>

      <div className="ux-guide-foot">
        <Btn icon="open" onClick={() => openLink(active.signup_url)}>
          Open {platformLabel(active.platform)} sign up
        </Btn>
        {onConnectPlatform && (
          <Btn icon="plug" main onClick={() => onConnectPlatform(active.platform)}>
            Sign in to {platformLabel(active.platform)}
          </Btn>
        )}
      </div>
    </div>
  )
}

export function AccountGuideDialog({
  onClose,
  onConnectPlatform
}: {
  onClose: () => void
  onConnectPlatform?: (platform: Platform) => void
}) {
  return (
    <Sheet title="Create an account" wide="wide" onClose={onClose}>
      {(close) => (
        <>
          <div className="dk-dialog-head">
            <h2>No account yet?</h2>
            <Btn icon="close" onClick={close} aria-label="Close" />
          </div>
          <AccountGuide
            onConnectPlatform={
              onConnectPlatform
                ? (p) => {
                    close()
                    onConnectPlatform(p)
                  }
                : undefined
            }
          />
        </>
      )}
    </Sheet>
  )
}
