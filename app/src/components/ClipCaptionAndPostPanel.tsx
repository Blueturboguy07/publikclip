import { Icon } from '../desk/ui'
import { useEffect, useRef, useState } from 'react'
import { openUrl } from '@tauri-apps/plugin-opener'
import { connectedAccountToOffer } from '../accounts/businessContext'
import type { Platform } from '../accounts/bridge'
import { bot } from '../api'
import { isTauriRuntime } from '../editor/bridge'
import { plainCaptionProblem } from '../desk/model'
import { openLink } from '../desk/source'
import { platformName } from '../desk/ui'
import type { CaptionAnswer, PostOutcome } from '../types'

export interface PostAccountOption {
  id: string
  label: string
  platform: string
}

export function adLabelBadge(label: string | null | undefined): { text: string; warn: boolean } | null {
  const v = (label ?? '').trim().toLowerCase()
  if (!v || v === 'none') return null
  if (v === 'missing') return { text: 'Ad label missing', warn: true }
  if (v === 'hashtag') return { text: 'Ad label: #ad', warn: false }
  if (v === 'platform switch') return { text: 'Ad label: platform switch', warn: false }
  return { text: `Ad label: ${label}`, warn: false }
}

/**
 * Per-clip caption editor (`caption-get` / `caption-set`) with live length limits,
 * ad-label preview, problems list, and `post-now` (never bypassing any bot check).
 */
export function ClipCaptionAndPostPanel({
  clipId,
  accounts,
  defaultAccountId,
  allowPostNow,
  uncertainAccountId,
  preparePost,
  onChanged
}: {
  clipId: string
  accounts: PostAccountOption[]
  defaultAccountId?: string | null
  allowPostNow: boolean
  uncertainAccountId?: string
  preparePost?: () => Promise<string>
  onChanged?: () => void
}) {
  const [data, setData] = useState<CaptionAnswer | null>(null)
  const [title, setTitle] = useState('')
  const [caption, setCaption] = useState('')
  const [loading, setLoading] = useState(true)
  const [loadErr, setLoadErr] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [saveMsg, setSaveMsg] = useState<{ ok: boolean; text: string } | null>(null)

  // The account the person picked for this clip wins; the clip's own account is only the start value.
  const [picked, setPicked] = useState<{ clip: string; account: string } | null>(null)
  const known = (id: string | null | undefined) => (id && accounts.some((a) => a.id === id) ? id : null)
  const postAccount =
    known(picked?.clip === clipId ? picked.account : null) ?? known(defaultAccountId) ?? accounts[0]?.id ?? ''
  const [posting, setPosting] = useState(false)
  const postingRef = useRef(false)
  const [attemptResult, setPostMsg] = useState<{
    outcome: PostOutcome
    reason?: string | null
    url?: string | null
    account: PostAccountOption
  } | null>(null)
  const [checkError, setCheckError] = useState(false)
  const uncertainAccount = accounts.find((a) => a.id === uncertainAccountId)
  const postMsg = attemptResult ?? (uncertainAccount ? { outcome: 'unknown' as const, account: uncertainAccount } : null)

  useEffect(() => {
    let alive = true
    setLoading(true)
    setLoadErr(null)
    setSaveMsg(null)
    setPostMsg(null)
    setCheckError(false)
    if (!isTauriRuntime()) {
      setLoading(false)
      setLoadErr('Caption and Post now controls require the desktop app.')
      return
    }
    void bot
      .captionGet(clipId)
      .then((res) => {
        if (!alive) return
        setLoading(false)
        if (res.ok) {
          setData(res)
          setTitle(res.title ?? '')
          setCaption(res.caption ?? '')
        } else {
          setLoadErr(res.error || 'Could not load clip caption.')
        }
      })
      .catch(() => {
        if (!alive) return
        setLoading(false)
        setLoadErr('Could not reach the posting bot.')
      })
    return () => {
      alive = false
    }
  }, [clipId])

  const titleLimit = typeof data?.title_limit === 'number' ? data.title_limit : 69
  const captionLimit = typeof data?.caption_limit === 'number' ? data.caption_limit : 2200
  const problems = Array.isArray(data?.problems) ? data.problems : []
  const titleOver = title.length > titleLimit
  const captionOver = caption.length > captionLimit
  const unsaved = data !== null && (title !== (data.title ?? '') || caption !== (data.caption ?? ''))

  async function handleSaveCaption(): Promise<boolean> {
    if (saving || !isTauriRuntime()) return false
    setSaving(true)
    setSaveMsg(null)
    try {
      const res = await bot.captionSet(clipId, { title, caption })
      if (res.ok) {
        setData(res)
        setTitle(res.title ?? '')
        setCaption(res.caption ?? '')
        setSaveMsg({ ok: true, text: 'Caption saved.' })
        onChanged?.()
        return true
      } else {
        setSaveMsg({ ok: false, text: res.error || 'Could not save caption.' })
      }
    } catch {
      setSaveMsg({ ok: false, text: 'Could not reach the posting bot.' })
    } finally {
      setSaving(false)
    }
    return false
  }

  async function handleClearCaption() {
    if (saving || !isTauriRuntime()) return
    setSaving(true)
    setSaveMsg(null)
    try {
      const res = await bot.captionSet(clipId, { clear: true })
      if (res.ok) {
        setData(res)
        setTitle(res.title ?? '')
        setCaption(res.caption ?? '')
        setSaveMsg({ ok: true, text: '<Icon name="undo" />Reset to automatic caption.' })
        onChanged?.()
      } else {
        setSaveMsg({ ok: false, text: res.error || 'Could not reset caption.' })
      }
    } catch {
      setSaveMsg({ ok: false, text: 'Could not reach the posting bot.' })
    } finally {
      setSaving(false)
    }
  }

  async function handlePostNow() {
    const account = accounts.find((a) => a.id === postAccount)
    if (!account || postingRef.current || saving || loading || loadErr ||
        postMsg?.outcome === 'posted' || postMsg?.outcome === 'unknown' ||
        titleOver || captionOver || !isTauriRuntime()) return
    postingRef.current = true
    setPosting(true)
    setPostMsg(null)
    let dispatched = false
    try {
      if (unsaved && !(await handleSaveCaption())) return
      const renderSha256 = await preparePost?.()
      dispatched = true
      const res = await bot.postNow(clipId, account.id, renderSha256 ? { renderSha256 } : undefined)
      const url = res.url ?? null
      const outcome = res.outcome ?? (res.ok
        ? (url ? 'posted' : 'unknown')
        : (res.code === 'bot_timeout' || res.code === 'bot_broken' ? 'unknown' : 'not_posted'))
      setPostMsg({ outcome, reason: res.reason || (res.ok ? null : res.error), url, account })
      if (outcome !== 'not_posted') onChanged?.()
    } catch (err) {
      setPostMsg(dispatched
        ? { outcome: 'unknown', account }
        : { outcome: 'not_posted', reason: err instanceof Error ? err.message : 'Could not get the clip ready.', account })
    } finally {
      postingRef.current = false
      setPosting(false)
    }
  }

  async function handleCheckAccount(account: PostAccountOption) {
    setCheckError(false)
    const profile = connectedAccountToOffer({ platform: account.platform as Platform, state: 'connected', handle: account.label })
    const url = profile?.url ?? (account.platform === 'youtube' ? 'https://studio.youtube.com/'
      : account.platform === 'instagram' ? 'https://www.instagram.com/' : 'https://www.tiktok.com/')
    try {
      await openUrl(url)
    } catch {
      setCheckError(true)
    }
  }

  return (
    <section className="ux-caption-panel" aria-label="Post caption and publishing">
      <div className="ux-caption-head">
        <strong>Post title and caption</strong>
        {data?.platform && <small>{platformName(data.platform)}</small>}
      </div>

      {loading ? (
        <p className="ux-caption-note">Loading caption...</p>
      ) : loadErr ? (
        <p className="ux-caption-err" role="alert">
          {loadErr}
        </p>
      ) : (
        <>
          <div className="ux-caption-field">
            <div className="ux-caption-label-row">
              <label htmlFor={`ux-cap-title-${clipId}`}>Title</label>
              <small className={titleOver ? 'ux-over' : ''}>
                {title.length}/{titleLimit}
              </small>
            </div>
            <input
              id={`ux-cap-title-${clipId}`}
              type="text"
              value={title}
              disabled={saving || posting}
              onChange={(e) => setTitle(e.target.value)}
              placeholder="Clip title"
            />
          </div>

          <div className="ux-caption-field">
            <div className="ux-caption-label-row">
              <label htmlFor={`ux-cap-body-${clipId}`}>Caption</label>
              <small className={captionOver ? 'ux-over' : ''}>
                {caption.length}/{captionLimit}
              </small>
            </div>
            <textarea
              id={`ux-cap-body-${clipId}`}
              rows={4}
              value={caption}
              disabled={saving || posting}
              onChange={(e) => setCaption(e.target.value)}
              placeholder="Post caption"
            />
            {data?.caption_limits && (
              <small className="ux-caption-limits">
                Limits: YouTube {data.caption_limits.youtube}, Instagram {data.caption_limits.instagram}, TikTok{' '}
                {data.caption_limits.tiktok}
              </small>
            )}
          </div>

          <p className="ux-caption-adlabel">
            {data?.ad_label ? (
              <strong>{adLabelBadge(data.ad_label)?.text ?? `Ad label: ${data.ad_label}`}</strong>
            ) : (
              'No ad label added.'
            )}
          </p>

          {problems.length > 0 && (
            <ul className="ux-caption-problems" role="alert">
              {problems.map((p, idx) => (
                <li key={idx}>{plainCaptionProblem(p)}</li>
              ))}
            </ul>
          )}

          <div className="ux-caption-acts">
            <button
              type="button"
              className="ux-mini-btn"
              disabled={saving || posting || titleOver || captionOver}
              onClick={() => void handleSaveCaption()}
            >
              <Icon name="check" />{saving ? 'Saving...' : 'Save caption'}
            </button>
            {data?.exact && (
              <button
                type="button"
                className="ux-mini-btn"
                disabled={saving || posting}
                onClick={() => void handleClearCaption()}
              >
                <Icon name="undo" />Reset to auto
              </button>
            )}
          </div>

          {saveMsg && (
            <p className={saveMsg.ok ? 'ux-caption-ok' : 'ux-caption-err'} role={saveMsg.ok ? 'status' : 'alert'}>
              {saveMsg.text}
            </p>
          )}
        </>
      )}

      {(allowPostNow || postMsg?.outcome === 'unknown' || postMsg?.outcome === 'posted') && accounts.length > 0 && (
        <div className="ux-postnow-box">
          <div className="ux-caption-head">
            <strong>Post now</strong>
            <small>{unsaved ? 'Your new text is saved first' : 'Uses all normal bot checks'}</small>
          </div>
          <div className="ux-postnow-row">
            <select
              aria-label="Account for Post now"
              value={postAccount}
              disabled={posting || postMsg?.outcome === 'unknown' || postMsg?.outcome === 'posted'}
              onChange={(e) => setPicked({ clip: clipId, account: e.target.value })}
            >
              {accounts.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.label} ({a.platform})
                </option>
              ))}
            </select>
            {postMsg?.outcome === 'unknown' ? (
              <button type="button" className="ux-mini-btn" onClick={() => void handleCheckAccount(postMsg.account)}>
                Check account
              </button>
            ) : (
              <button
                type="button"
                className="ux-mini-btn ux-mini-btn-main"
                disabled={posting || saving || loading || Boolean(loadErr) || !postAccount ||
                  postMsg?.outcome === 'posted' || titleOver || captionOver}
                onClick={() => void handlePostNow()}
              >
                {posting ? 'Posting...' : postMsg?.outcome === 'not_posted' ? 'Retry' : 'Post now'}
              </button>
            )}
          </div>
          {postMsg?.outcome === 'posted' && (
            <p className="ux-caption-ok" role="status">
              {postMsg.url ? (
                <>Posted. <button type="button" className="ux-mini-btn" onClick={() => openLink(postMsg.url!)}>
                  View post
                </button></>
              ) : 'Posted.'}
            </p>
          )}
          {postMsg?.outcome === 'not_posted' && (
            <p className="ux-caption-err" role="alert">Not posted: {postMsg.reason || 'Please try again.'}</p>
          )}
          {postMsg?.outcome === 'unknown' && (
            <p className="ux-caption-err" role="alert">
              Check the account first.{checkError && ` Open ${postMsg.account.label} to look for the post.`}
            </p>
          )}
        </div>
      )}
    </section>
  )
}
