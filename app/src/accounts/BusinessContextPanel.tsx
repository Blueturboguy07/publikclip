import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { openUrl } from '@tauri-apps/plugin-opener'
import { businessContext } from '../api'
import type { BusinessSocialKind, BusinessSource } from '../types'
import { AccBtn as Btn } from './AccBtn'
import type { LlmEngine } from './bridge'
import {
  buildSourceFactsLine,
  classifyBusinessInput,
  isFreshWithinCache,
  isPaidKind,
  kindLabel,
  mergeOfferedProfiles,
  priceLineBeforeClick,
  SOCIAL_MAX_PRICE_TEXT
} from './businessContext'
import type { ConnectedAccountLike, OfferedProfile } from './businessContext'
import { useBotApp } from './useBotApp'

const BARE_PLATFORMS: { id: BusinessSocialKind; label: string }[] = [
  { id: 'instagram', label: 'Instagram' },
  { id: 'tiktok', label: 'TikTok' },
  { id: 'youtube', label: 'YouTube' }
]

interface Props {
  llm: LlmEngine
  variant: 'onboarding' | 'home'
  accounts?: readonly ConnectedAccountLike[]
  onSourcesCountChange?: (count: number) => void
}

interface PanelError {
  message: string
  topUpUrl?: string | null
}

function offerHeading(offers: readonly OfferedProfile[]): string {
  const hasConnected = offers.some((o) => o.origin === 'connected')
  const hasWebsite = offers.some((o) => o.origin === 'website')
  if (hasConnected && hasWebsite) return 'Connected & linked profiles'
  if (hasConnected) return 'Connected accounts'
  return 'Found on your website'
}

/**
 * Business context input, offered profile discovery (connected accounts + website links),
 * and compact saved facts list (BC1-BC10).
 */
export function BusinessContextPanel({ llm, variant, accounts: extraAccounts, onSourcesCountChange }: Props) {
  const { accounts: liveAccounts } = useBotApp()
  const [sources, setSources] = useState<BusinessSource[]>([])
  const [input, setInput] = useState('')
  const [barePlatform, setBarePlatform] = useState<BusinessSocialKind>('instagram')
  const [readingTarget, setReadingTarget] = useState<string | null>(null)
  const [busyId, setBusyId] = useState<string | null>(null)
  const [error, setError] = useState<PanelError | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const mountedRef = useRef(true)

  useEffect(() => {
    mountedRef.current = true
    void businessContext.list().then((res) => {
      if (!mountedRef.current) return
      if (res.ok && Array.isArray(res.sources)) {
        setSources(res.sources)
      }
    })
    return () => {
      mountedRef.current = false
    }
  }, [])

  useEffect(() => {
    onSourcesCountChange?.(sources.length)
  }, [sources.length, onSourcesCountChange])

  const classified = useMemo(
    () => classifyBusinessInput(input, barePlatform),
    [input, barePlatform]
  )
  const priceInfo = useMemo(
    () => priceLineBeforeClick(classified, llm),
    [classified, llm]
  )

  const combinedAccounts = useMemo<ConnectedAccountLike[]>(() => {
    if (!extraAccounts || extraAccounts.length === 0) return liveAccounts
    return [...liveAccounts, ...extraAccounts]
  }, [liveAccounts, extraAccounts])

  // BC3: Connected accounts (reactive) + website-discovered links, deduped, never auto-read.
  const offeredProfiles = useMemo<OfferedProfile[]>(
    () => mergeOfferedProfiles(combinedAccounts, sources),
    [combinedAccounts, sources]
  )

  const handleRead = useCallback(
    async (raw: string, platformOverride?: BusinessSocialKind | null, label?: string) => {
      const trimmed = raw.trim()
      if (!trimmed || readingTarget !== null) return

      const check = classifyBusinessInput(trimmed, platformOverride ?? barePlatform)
      if (check.paid && llm !== 'publik') {
        setNotice(null)
        setError({ message: 'Reading posts needs Publik API' })
        return
      }

      setError(null)
      setNotice(null)
      setReadingTarget(label || trimmed)

      const res = await businessContext.read(trimmed, {
        platform: platformOverride ?? (check.isBareHandle ? barePlatform : null),
        llm
      })

      if (!mountedRef.current) return
      setReadingTarget(null)

      if (!res.ok) {
        setError({
          message: res.error || 'Could not read that source.',
          topUpUrl: res.top_up_url ?? null
        })
        if (Array.isArray(res.sources)) setSources(res.sources)
        return
      }

      if (Array.isArray(res.sources)) setSources(res.sources)
      if (trimmed === input.trim()) setInput('')
      if (res.reused) {
        setNotice('Reused saved read (cached for 7 days, no extra charge).')
      }
    },
    [barePlatform, input, llm, readingTarget]
  )

  const onSubmit = (e: React.FormEvent) => {
    e.preventDefault()
    void handleRead(input, classified.isBareHandle ? barePlatform : null)
  }

  const handleRefresh = useCallback(
    async (src: BusinessSource) => {
      if (busyId || readingTarget) return
      if (isPaidKind(src.kind) && llm !== 'publik') {
        setNotice(null)
        setError({ message: 'Reading posts needs Publik API' })
        return
      }

      setError(null)
      setNotice(null)
      setBusyId(src.id)
      const res = await businessContext.refresh(src.id, { llm })
      if (!mountedRef.current) return
      setBusyId(null)

      if (!res.ok) {
        setError({
          message: res.error || 'Could not read that source again.',
          topUpUrl: res.top_up_url ?? null
        })
        return
      }
      if (Array.isArray(res.sources)) setSources(res.sources)
      if (res.reused) {
        setNotice(`Saved posts for ${src.name} are reused for 7 days (no new charge).`)
      }
    },
    [busyId, llm, readingTarget]
  )

  const handleRemove = useCallback(
    async (src: BusinessSource) => {
      if (busyId) return
      setError(null)
      setNotice(null)
      setBusyId(src.id)
      const res = await businessContext.remove(src.id)
      if (!mountedRef.current) return
      setBusyId(null)
      if (res.ok && Array.isArray(res.sources)) {
        setSources(res.sources)
      }
    },
    [busyId]
  )

  const handleClearAll = useCallback(async () => {
    if (busyId) return
    setError(null)
    setNotice(null)
    setBusyId('__clear__')
    const res = await businessContext.clear()
    if (!mountedRef.current) return
    setBusyId(null)
    if (res.ok) setSources([])
  }, [busyId])

  const busy = readingTarget !== null

  return (
    <section
      className={variant === 'onboarding' ? 'bc-panel bc-panel-ob' : 'bc-panel bc-panel-home'}
      aria-label="Business context"
    >
      <div className="bc-head">
        <div className="bc-head-copy">
          {variant === 'onboarding' ? (
            <span className="ob-label">Your business (optional)</span>
          ) : (
            <h2>Your business</h2>
          )}
          <p className="bc-sub">
            Add your site or profile to match your brand. Kept private here.
          </p>
        </div>
        {variant === 'home' && sources.length > 1 && (
          <Btn onClick={() => void handleClearAll()} disabled={busy || busyId !== null}>
            Clear all
          </Btn>
        )}
      </div>

      <form className="bc-form" onSubmit={onSubmit}>
        <div className="bc-input-row">
          <input
            type="text"
            className="acc-input bc-input"
            value={input}
            onChange={(e) => {
              setInput(e.target.value)
              if (error) setError(null)
              if (notice) setNotice(null)
            }}
            placeholder="Your website or @handle"
            aria-label="Your website or @handle"
            disabled={busy}
          />
          <Btn main type="submit" disabled={busy || !input.trim()}>
            {busy ? 'Reading...' : 'Read'}
          </Btn>
        </div>

        {classified.isBareHandle && (
          <div className="bc-plat-row" role="radiogroup" aria-label="Platform for handle">
            <span className="bc-plat-hint">Read handle as:</span>
            {BARE_PLATFORMS.map((p) => (
              <button
                key={p.id}
                type="button"
                role="radio"
                aria-checked={barePlatform === p.id}
                className={barePlatform === p.id ? 'bc-plat-pill on' : 'bc-plat-pill'}
                onClick={() => {
                  setBarePlatform(p.id)
                  if (error) setError(null)
                }}
                disabled={busy}
              >
                {p.label}
              </button>
            ))}
          </div>
        )}

        <p className={priceInfo.blockedByEngine ? 'bc-price bc-price-warn' : 'bc-price'}>
          {priceInfo.text}
        </p>
      </form>

      {busy && (
        <div className="bc-reading" role="status" aria-live="polite">
          <span className="bc-reading-dot" aria-hidden="true" />
          <span>Reading {readingTarget}... You can still pick a video, connect an account, or skip.</span>
        </div>
      )}

      {error && (
        <div className="bc-err" role="alert">
          <span>{error.message}</span>
          {error.topUpUrl && (
            <Btn main onClick={() => void openUrl(error.topUpUrl!)}>
              Add credit
            </Btn>
          )}
        </div>
      )}

      {notice && !error && (
        <p className="bc-notice" role="status">
          {notice}
        </p>
      )}

      {offeredProfiles.length > 0 && (
        <div className="bc-offered">
          <span className="ob-label">{offerHeading(offeredProfiles)}</span>
          <div className="bc-offered-list">
            {offeredProfiles.map((prof) => {
              const paid = isPaidKind(prof.kind)
              const blocked = paid && llm !== 'publik'
              const priceTag = !paid
                ? 'Free'
                : blocked
                  ? 'Needs Publik API'
                  : SOCIAL_MAX_PRICE_TEXT
              const labelHandle = prof.handle
                ? prof.id.startsWith('youtube:channel:')
                  ? prof.handle
                  : `@${prof.handle.replace(/^@+/, '')}`
                : prof.url
              return (
                <button
                  key={prof.id}
                  type="button"
                  className="bc-offer-chip"
                  disabled={busy}
                  onClick={() => void handleRead(prof.url, prof.kind, `${kindLabel(prof.kind)} ${labelHandle}`)}
                >
                  <span className="bc-offer-main">
                    <strong>{kindLabel(prof.kind)}</strong> {labelHandle}
                  </span>
                  <span className={blocked ? 'bc-offer-price bc-price-warn' : 'bc-offer-price'}>
                    {priceTag}
                  </span>
                </button>
              )
            })}
          </div>
        </div>
      )}

      {sources.length > 0 && (
        <ul className="bc-list" aria-label="Saved business sources">
          {sources.map((src) => {
            const factsLine = buildSourceFactsLine(src)
            const paid = isPaidKind(src.kind)
            const fresh = paid && isFreshWithinCache(src)
            const refreshLabel = !paid
              ? 'Read again'
              : fresh
                ? 'Read again'
                : `Read again (${SOCIAL_MAX_PRICE_TEXT})`
            const rowBusy = busy || busyId === src.id

            return (
              <li key={src.id} className="bc-item">
                <div className="bc-item-top">
                  <div className="bc-item-id">
                    <span className="bc-kind">{kindLabel(src.kind)}</span>
                    <strong className="bc-name">{src.name || src.url}</strong>
                  </div>
                  <div className="bc-item-actions">
                    <button
                      type="button"
                      className="bc-mini-btn"
                      onClick={() => void handleRefresh(src)}
                      disabled={rowBusy}
                    >
                      {busyId === src.id ? 'Working...' : refreshLabel}
                    </button>
                    <button
                      type="button"
                      className="bc-mini-btn"
                      onClick={() => void handleRemove(src)}
                      disabled={rowBusy}
                    >
                      Remove
                    </button>
                  </div>
                </div>
                {factsLine && (
                  <p className="bc-facts-line" title={factsLine}>
                    {factsLine}
                  </p>
                )}
              </li>
            )
          })}
        </ul>
      )}
    </section>
  )
}
