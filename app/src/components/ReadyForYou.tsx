import { useCallback, useEffect, useRef, useState } from 'react'
import { openUrl, revealItemInDir } from '@tauri-apps/plugin-opener'
import { bot } from '../api'
import { isPastedSource } from '../desk/pastedCampaign'
import { sourceName } from '../desk/campaigns'
import { fmtCount, fmtUsd, plainCaptionProblem } from '../desk/model'
import { Btn, platformName } from '../desk/ui'
import { isTauriRuntime, mediaUrl } from '../editor/bridge'
import type { ReviewClip, ReviewList } from '../types'
import './ready-for-you.css'

export const READY_VIEW = 'ready-for-you'
const when = (date: string) => new Intl.DateTimeFormat(undefined, {
  month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'
}).format(new Date(date))

function fmtCountdown(secondsLeft: number): string {
  const clamped = Math.max(0, Math.floor(secondsLeft))
  const mins = Math.floor(clamped / 60)
  const secs = clamped % 60
  return `${mins}m ${String(secs).padStart(2, '0')}s`
}

export function useReviewList() {
  const [data, setData] = useState<ReviewList | null>(null)
  const [error, setError] = useState('')
  const latest = useRef(0)
  const refresh = useCallback(async () => {
    if (!isTauriRuntime()) return
    const request = ++latest.current
    try {
      const result = await bot.reviewList()
      if (request !== latest.current) return
      if (!result.ok) {
        setError(result.error)
        return
      }
      setData(result)
      setError('')
    } catch {
      if (request === latest.current) setError('Could not read clips from the bot.')
    }
  }, [])
  useEffect(() => {
    void refresh()
    const timer = window.setInterval(refresh, 8000)
    return () => {
      window.clearInterval(timer)
      latest.current += 1
    }
  }, [refresh])
  return { data, error, refresh }
}

function ReviewCard({ clip, refresh, onHandedIn }: {
  clip: ReviewClip; refresh: () => Promise<void>; onHandedIn: (id: string) => void
}) {
  const [caption, setCaption] = useState<string | null>(null)
  const [link, setLink] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState('')
  const [hint, setHint] = useState('')
  const running = useRef(false)
  const waiting = clip.state === 'waiting'
  const approved = clip.state === 'approved'
  const available = waiting || approved
  const pasted = isPastedSource(clip.marketplace) && typeof clip.hand_in_required === 'boolean'
  const needsHandIn = clip.state === 'posted' && clip.hand_in_required === true && clip.handed_in !== true
  const [nowMs, setNowMs] = useState(() => Date.now())
  useEffect(() => {
    if (!needsHandIn || !clip.hand_in_deadline_at) return
    setNowMs(Date.now())
    const id = window.setInterval(() => setNowMs(Date.now()), 1000)
    return () => window.clearInterval(id)
  }, [needsHandIn, clip.hand_in_deadline_at])
  const deadlineMs = clip.hand_in_deadline_at ? Date.parse(clip.hand_in_deadline_at) : Number.NaN
  const secondsLeft = Number.isFinite(deadlineMs)
    ? Math.max(0, Math.floor((deadlineMs - nowMs) / 1000))
    : (clip.hand_in_seconds_left ?? null)
  const windowExpired = Boolean(
    clip.hand_in_expired || (Number.isFinite(deadlineMs) && nowMs > deadlineMs)
  )
  const handIn = async (url: string, destination: string) => {
    await navigator.clipboard.writeText(url)
    await openUrl(destination)
    setHint('Post link copied. Paste it on the campaign page.')
  }
  const run = async (action: () => Promise<void>) => {
    if (running.current) return
    running.current = true
    setBusy(true)
    setProblem('')
    setHint('')
    try {
      await action()
    } catch (err) {
      setProblem(plainCaptionProblem(err instanceof Error ? err.message : String(err)))
    } finally {
      await refresh()
      running.current = false
      setBusy(false)
    }
  }

  return (
    <article className="review-card">
      {clip.video && <video src={mediaUrl(clip.video)} aria-label={`Preview of ${clip.campaign}`} controls playsInline preload="metadata" />}
      <div className="review-detail">
        <header>
          <h2>{clip.campaign}</h2>
          <p>{sourceName(clip.marketplace)} · {platformName(clip.platform)} · @{clip.account.replace(/^@/, '')}
            {clip.cpm !== null && <> · {fmtUsd(clip.cpm)} per 1,000 views</>}
            {!!clip.min_views && <> · {fmtCount(clip.min_views)} views to earn</>}
            {clip.max_payout != null && <> · Up to {fmtUsd(clip.max_payout)}</>}
          </p>
        </header>
        {available && <p className="review-until">Use by {when(clip.expires_at)}</p>}
        {approved && <p role="status">{clip.wait_until ? `Approved. Posting after ${when(clip.wait_until)}.` : 'Approved. Waiting to post.'}</p>}
        {clip.state === 'posting' && <p role="status">Posting</p>}
        {clip.state === 'posted' && <p>Posted{clip.posted_at && ` ${when(clip.posted_at)}`}</p>}
        {needsHandIn && (
          <div className="review-hand-in" data-testid="hand-in-box">
            <p><strong>Hand in for {clip.campaign}</strong></p>
            {clip.post_url && (
              <p>Ready-to-paste link: <code data-testid="hand-in-link">{clip.post_url}</code></p>
            )}
            {clip.hand_in_window_minutes && clip.hand_in_deadline_at && (
              <p className="review-until" role="status" data-testid="hand-in-countdown">
                {windowExpired
                  ? `The ${clip.hand_in_window_minutes}-minute hand-in window passed at ${when(clip.hand_in_deadline_at)}.`
                  : secondsLeft !== null
                    ? `${fmtCountdown(secondsLeft)} left to hand in (within ${clip.hand_in_window_minutes} min, by ${when(clip.hand_in_deadline_at)}).`
                    : `Hand in within ${clip.hand_in_window_minutes} min (by ${when(clip.hand_in_deadline_at)}).`}
              </p>
            )}
          </div>
        )}
        {clip.state === 'expired' && !clip.note && <p role="status">Expired</p>}
        {clip.note && !clip.wait_until && <p className="review-until">{clip.note}</p>}
        {available && caption === null && <p className="review-caption">{clip.caption}</p>}
        {available && caption !== null && (
          <form onSubmit={(event) => {
            event.preventDefault()
            void run(async () => {
              const result = await bot.captionSet(clip.id, { title: clip.title, caption })
              if (!result.ok) throw new Error(result.error)
              if (result.problems.length) throw new Error(result.problems.join('. '))
              setCaption(null)
            })
          }}>
            <label className="review-field">Caption
              <textarea rows={4} value={caption} onChange={(event) => setCaption(event.currentTarget.value)} />
            </label>
            <div className="review-actions">
              <Btn icon="check" type="submit" main disabled={busy}>Save caption</Btn>
              <Btn icon="close" onClick={() => { setCaption(null); setProblem('') }}>Cancel</Btn>
            </div>
          </form>
        )}
        {clip.manual && waiting && link !== null && (
          <form onSubmit={(event) => event.preventDefault()}>
            <label className="review-field">Public post link
              <input type="url" value={link} onChange={(event) => setLink(event.currentTarget.value)} placeholder="https://" required />
            </label>
            <div className="review-actions">
              <Btn icon="open" type="submit" main disabled={busy || !link.trim()} onClick={(event) => {
                const gesture = event.nativeEvent
                void run(async () => {
                  const result = await bot.reviewManualRecord(gesture, clip.id, clip.revision, link.trim())
                  if (!result.ok) throw new Error(result.error)
                  setLink(null)
                  if (!pasted && result.hand_in_required !== true) await handIn(result.post_url, result.campaign_url)
                })
              }}>{pasted ? 'Save post link' : 'Open campaign'}</Btn>
              <Btn icon="close" onClick={() => { setLink(null); setProblem('') }}>Cancel</Btn>
            </div>
          </form>
        )}
        {(needsHandIn || caption === null && link === null) && (
          <div className="review-actions">
            {waiting && !clip.manual && (
              <Btn icon="send" main disabled={busy} onClick={(event) => {
                const gesture = event.nativeEvent
                void run(async () => {
                  const result = await bot.reviewApprove(gesture, clip.id, clip.revision)
                  if (!result.ok) throw new Error(result.error)
                })
              }}>{pasted ? 'Post clip' : 'Post and hand in'}</Btn>
            )}
            {waiting && clip.manual && (
              <>
                <Btn icon="send" main disabled={busy} onClick={(event) => {
                  const gesture = event.nativeEvent
                  void run(async () => {
                    const result = await bot.reviewManualPost(gesture, clip.id, clip.revision)
                    if (!result.ok) throw new Error(result.error)
                    await navigator.clipboard.writeText(result.caption)
                    await openUrl(result.upload_url)
                    await revealItemInDir(result.video)
                    setHint(clip.platform === 'instagram' ? 'Caption copied. Choose Create on Instagram.' : 'Caption copied. Drag the video into the upload page.')
                  })
                }}>Post it</Btn>
                <Btn icon="open" disabled={busy || !clip.campaign_url} onClick={() => setLink('')}>
                  {pasted ? 'Add post link' : 'Hand it in'}
                </Btn>
              </>
            )}
            {available && (
              <>
                <Btn icon="edit" disabled={busy} onClick={() => { setCaption(clip.caption); setProblem('') }}>Edit caption</Btn>
                <Btn icon="close" disabled={busy} onClick={() => void run(async () => {
                  const result = await bot.reviewSkip(clip.id)
                  if (!result.ok) throw new Error(result.error)
                })}>Skip</Btn>
              </>
            )}
            {clip.state === 'skipped' && (
              <Btn icon="undo" disabled={busy} onClick={() => void run(async () => {
                const result = await bot.reviewUndo(clip.id)
                if (!result.ok) throw new Error(result.error)
              })}>Undo skip</Btn>
            )}
            {needsHandIn && (
              <>
                <Btn icon="copy" disabled={busy || !clip.post_url} onClick={() => void run(async () => {
                  await navigator.clipboard.writeText(clip.post_url!)
                  setHint('Post link copied.')
                })}>Copy post link</Btn>
                <Btn icon="open" disabled={busy || !clip.campaign_url} onClick={() => void run(() => openUrl(clip.campaign_url!))}>
                  Open campaign
                </Btn>
                <Btn icon="check" main disabled={busy} onClick={() => void run(async () => {
                  const result = await bot.campaignHandedIn(clip.id)
                  if (!result.ok) {
                    setProblem(result.error)
                    return
                  }
                  onHandedIn(clip.id)
                })}>I handed it in</Btn>
              </>
            )}
            {clip.state === 'posted' && !pasted && !needsHandIn && clip.manual && clip.post_url && clip.campaign_url && (
              <Btn icon="open" disabled={busy} onClick={() => void run(() => handIn(clip.post_url!, clip.campaign_url!))}>Hand it in</Btn>
            )}
            {clip.state === 'posted' && clip.post_url && (
              <Btn icon="open" disabled={busy} onClick={() => void run(() => openUrl(clip.post_url!))}>View post</Btn>
            )}
          </div>
        )}
        {problem && <p className="dk-problem" role="alert">{problem}</p>}
        {hint && <p role="status">{hint}</p>}
      </div>
    </article>
  )
}

export default function ReadyForYou() {
  const { data, error, refresh } = useReviewList()
  const [handedIn, setHandedIn] = useState<Set<string>>(() => new Set())
  const clips = (data?.clips ?? []).filter((clip) => !handedIn.has(clip.id))
  return (
    <section className="review-list" aria-label="Ready for you">
      {error && <p className="dk-problem" role="alert">{error}</p>}
      {!error && clips.length === 0 && <p className="review-empty">
        {data || !isTauriRuntime() ? 'No clips waiting for you.' : 'Reading clips…'}
      </p>}
      {clips.map((clip) => (
        <ReviewCard key={clip.id} clip={clip} refresh={refresh}
          onHandedIn={(id) => setHandedIn((old) => new Set(old).add(id))} />
      ))}
    </section>
  )
}
