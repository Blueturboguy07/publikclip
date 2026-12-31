import { useEffect, useId, useMemo, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { bot } from '../api'
import { normalizeBriefAnswer } from '../desk/campaigns'
import { Btn, platformName } from '../desk/ui'
import type {
  BotAnswer,
  CampaignBriefAnswer,
  CampaignBriefItem,
  SourceAddAnswer
} from '../types'

interface StatusNotice {
  tone: 'info' | 'ok' | 'error'
  text: string
}

function dedupeLinks(list: readonly string[]): string[] {
  const out: string[] = []
  const seen = new Set<string>()
  for (const raw of list) {
    const u = typeof raw === 'string' ? raw.trim() : ''
    if (u && !seen.has(u)) {
      seen.add(u)
      out.push(u)
    }
  }
  return out
}



function plainSourceError(res: BotAnswer<SourceAddAnswer>): string {
  if (res.ok) return 'That link cannot be used.'
  const check = (res as { check?: { reason?: string } }).check
  const reason = (res.error || check?.reason || '').trim()
  return reason || 'That link cannot be used.'
}

export function OwnFootagePanel({
  campaignId,
  initialLinks,
  savedLinks,
  remoteOnly,
  onSaveLinks,
  onChanged
}: {
  campaignId: string
  initialLinks: string[]
  savedLinks?: string[]
  remoteOnly: boolean
  onSaveLinks: (campaignId: string, links: string[]) => void
  onChanged: () => void
}) {
  const inputId = useId()
  const [draft, setDraft] = useState('')
  const [checking, setChecking] = useState(false)
  const [removingUrl, setRemovingUrl] = useState<string | null>(null)
  const [notice, setNotice] = useState<StatusNotice | null>(null)

  const activeIdRef = useRef(campaignId)
  const addBusyRef = useRef(false)
  const removeBusyRef = useRef(false)
  const reqSeqRef = useRef(0)

  const links = useMemo(
    () => (savedLinks !== undefined ? dedupeLinks(savedLinks) : dedupeLinks(initialLinks)),
    [savedLinks, initialLinks]
  )

  useEffect(() => {
    activeIdRef.current = campaignId
    reqSeqRef.current += 1
    addBusyRef.current = false
    removeBusyRef.current = false
    setDraft('')
    setChecking(false)
    setRemovingUrl(null)
    setNotice(null)
    return () => {
      activeIdRef.current = ''
      reqSeqRef.current += 1
      addBusyRef.current = false
      removeBusyRef.current = false
    }
  }, [campaignId])

  const handleAdd = async (e: FormEvent) => {
    e.preventDefault()
    if (remoteOnly || addBusyRef.current) return
    const raw = draft.trim()
    if (!raw) {
      setNotice({ tone: 'error', text: 'Paste a footage link or file path.' })
      return
    }
    const targetId = campaignId
    const seq = ++reqSeqRef.current
    addBusyRef.current = true
    setChecking(true)
    setNotice({ tone: 'info', text: 'Checking link...' })
    try {
      const res = await bot.sourceAdd(targetId, raw)
      if (activeIdRef.current !== targetId || reqSeqRef.current !== seq) return
      if (!res.ok) {
        setNotice({ tone: 'error', text: plainSourceError(res) })
        return
      }
      const nextLinks = Array.isArray(res.sources)
        ? dedupeLinks(res.sources)
        : dedupeLinks([...links, res.url || raw])
      onSaveLinks(targetId, nextLinks)
      setDraft('')
      setNotice({ tone: 'ok', text: 'Added' })
      onChanged()
    } catch {
      if (activeIdRef.current !== targetId || reqSeqRef.current !== seq) return
      setNotice({ tone: 'error', text: 'Could not reach the posting bot.' })
    } finally {
      if (activeIdRef.current === targetId && reqSeqRef.current === seq) {
        addBusyRef.current = false
        setChecking(false)
      }
    }
  }

  const handleRemove = async (url: string) => {
    if (remoteOnly || removeBusyRef.current || addBusyRef.current) return
    const targetId = campaignId
    const seq = ++reqSeqRef.current
    removeBusyRef.current = true
    setRemovingUrl(url)
    setNotice({ tone: 'info', text: 'Removing link...' })
    try {
      const res = await bot.sourceRemove(targetId, url)
      if (activeIdRef.current !== targetId || reqSeqRef.current !== seq) return
      if (!res.ok) {
        setNotice({ tone: 'error', text: res.error || 'Could not remove that link.' })
        return
      }
      const nextLinks = Array.isArray(res.sources)
        ? dedupeLinks(res.sources)
        : links.filter((u) => u !== url)
      onSaveLinks(targetId, nextLinks)
      setNotice({ tone: 'ok', text: 'Removed' })
      onChanged()
    } catch {
      if (activeIdRef.current !== targetId || reqSeqRef.current !== seq) return
      setNotice({ tone: 'error', text: 'Could not reach the posting bot.' })
    } finally {
      if (activeIdRef.current === targetId && reqSeqRef.current === seq) {
        removeBusyRef.current = false
        setRemovingUrl(null)
      }
    }
  }

  return (
    <section className="ux-detail-panel" aria-label="Add your own footage">
      <h3>Add your own footage</h3>
      {remoteOnly && (
        <p className="dk-ap-locked">
          Read-only here. Add or remove footage on the bot computer.
        </p>
      )}
      <form className="ux-footage-form" onSubmit={handleAdd}>
        <label className="dk-hide" htmlFor={inputId}>
          Footage link or file path
        </label>
        <input
          id={inputId}
          className="ux-footage-input"
          type="text"
          value={draft}
          disabled={remoteOnly || checking}
          placeholder="Paste a Twitch, Kick, YouTube, Drive, Dropbox, Frame.io, or file link"
          autoComplete="off"
          spellCheck={false}
          onChange={(e) => {
            setDraft(e.target.value)
            if (notice && notice.tone !== 'info') setNotice(null)
          }}
        />
        <Btn
          type="submit"
          icon="link"
          main={!remoteOnly}
          disabled={remoteOnly || checking}
        >
          {checking ? 'Checking...' : 'Add'}
        </Btn>
      </form>
      <p
        className={
          notice
            ? `ux-panel-status ux-panel-status-${notice.tone}`
            : 'dk-hide'
        }
        role="status"
        aria-live="polite"
      >
        {notice?.text ?? ''}
      </p>
      {links.length > 0 && (
        <ul className="ux-footage-list">
          {links.map((url) => {
            const busyThis = removingUrl === url
            return (
              <li key={url} className="ux-footage-item">
                <span className="ux-footage-url">{url}</span>
                <Btn
                  type="button"
                  icon="close"
                  disabled={remoteOnly || checking || removingUrl !== null}
                  onClick={() => void handleRemove(url)}
                >
                  {busyThis ? 'Removing...' : 'Remove'}
                </Btn>
              </li>
            )
          })}
        </ul>
      )}
    </section>
  )
}

interface BriefGroup {
  key: 'will_do' | 'will_check' | 'stops' | 'payout_risks'
  title: string
  tone: 'neutral' | 'check' | 'stop' | 'risk'
  items: CampaignBriefItem[]
}

const REVISION_CHANGE_CODES = new Set(['row_not_approvable', 'revision_changed', 'stale_revision'])

export function CampaignBriefPanel({
  campaignId,
  fallbackBrief,
  remoteOnly,
  onChanged
}: {
  campaignId: string
  fallbackBrief: CampaignBriefAnswer | null
  remoteOnly: boolean
  onChanged: () => void
}) {
  const [brief, setBrief] = useState<CampaignBriefAnswer | null>(fallbackBrief)
  const [loading, setLoading] = useState(!remoteOnly && !fallbackBrief)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [approvingRow, setApprovingRow] = useState<number | null>(null)
  const [notice, setNotice] = useState<StatusNotice | null>(null)

  const activeIdRef = useRef(campaignId)
  const fallbackBriefRef = useRef(fallbackBrief)
  fallbackBriefRef.current = fallbackBrief
  const loadSeqRef = useRef(0)
  const approveBusyRef = useRef(false)

  useEffect(() => {
    if (remoteOnly && fallbackBrief) {
      setBrief(fallbackBrief)
    }
  }, [remoteOnly, fallbackBrief])

  useEffect(() => {
    activeIdRef.current = campaignId
    const seq = ++loadSeqRef.current
    const initial = fallbackBriefRef.current
    approveBusyRef.current = false
    setApprovingRow(null)
    setNotice(null)
    setLoadError(null)
    setBrief(initial)

    if (remoteOnly) {
      setLoading(false)
      return () => {
        activeIdRef.current = ''
        loadSeqRef.current += 1
        approveBusyRef.current = false
      }
    }

    setLoading(!initial)
    void (async () => {
      try {
        const res = await bot.campaignBrief(campaignId)
        if (activeIdRef.current !== campaignId || loadSeqRef.current !== seq) return
        if (!res.ok) {
          if (!initial) {
            setLoadError(res.error || 'Could not read the brief yet.')
          }
          return
        }
        setBrief(normalizeBriefAnswer(res, campaignId))
        setLoadError(null)
      } catch {
        if (activeIdRef.current !== campaignId || loadSeqRef.current !== seq) return
        if (!initial) {
          setLoadError('Could not reach the posting bot.')
        }
      } finally {
        if (activeIdRef.current === campaignId && loadSeqRef.current === seq) {
          setLoading(false)
        }
      }
    })()
    return () => {
      activeIdRef.current = ''
      loadSeqRef.current += 1
      approveBusyRef.current = false
    }
  }, [campaignId, remoteOnly])

  const groups: BriefGroup[] = useMemo(() => {
    if (!brief) return []
    const all: BriefGroup[] = [
      { key: 'will_do', title: 'Will do', tone: 'neutral', items: brief.will_do },
      { key: 'will_check', title: 'Will check', tone: 'check', items: brief.will_check },
      { key: 'stops', title: 'Stops', tone: 'stop', items: brief.stops },
      { key: 'payout_risks', title: 'Can cost the payout', tone: 'risk', items: brief.payout_risks }
    ]
    return all.filter((g) => g.items.length > 0)
  }, [brief])

  const handleApprove = async (rowNumber: number) => {
    if (remoteOnly || approveBusyRef.current || !brief || !brief.revision) return
    const targetId = campaignId
    const sentRevision = brief.revision
    const seq = ++loadSeqRef.current
    approveBusyRef.current = true
    setApprovingRow(rowNumber)
    setNotice({ tone: 'info', text: 'Approving...' })
    try {
      const res = await bot.campaignBriefApprove(targetId, sentRevision, rowNumber)
      if (activeIdRef.current !== targetId || loadSeqRef.current !== seq) return

      if (!res.ok) {
        if ((res.code && REVISION_CHANGE_CODES.has(res.code)) || /revision/i.test(res.error || '')) {
          const freshRes = await bot.campaignBrief(targetId)
          if (activeIdRef.current !== targetId || loadSeqRef.current !== seq) return
          if (freshRes.ok) {
            const fresh = normalizeBriefAnswer(freshRes, targetId)
            setBrief(fresh)
            setLoadError(null)
            const changed =
              res.code === 'revision_changed' ||
              res.code === 'stale_revision' ||
              (Boolean(fresh.revision) && fresh.revision !== sentRevision)
            setNotice({
              tone: 'error',
              text: changed
                ? 'The brief changed. Reloaded the latest version.'
                : res.error || 'Reloaded the brief. Choose a row that can still be approved.'
            })
            return
          }
        }
        setNotice({ tone: 'error', text: res.error || 'Could not approve this row.' })
        return
      }

      const hasBuckets =
        Array.isArray(res.will_do) ||
        Array.isArray(res.will_check) ||
        Array.isArray(res.stops) ||
        Array.isArray(res.payout_risks)
      if (hasBuckets) {
        setBrief(normalizeBriefAnswer(res, targetId))
      }

      try {
        const refreshed = await bot.campaignBrief(targetId)
        if (activeIdRef.current !== targetId || loadSeqRef.current !== seq) return
        if (refreshed.ok) {
          setBrief(normalizeBriefAnswer(refreshed, targetId))
        }
      } catch {
        // Keep the updated brief already returned by campaign-brief-approve.
      }
      if (activeIdRef.current !== targetId || loadSeqRef.current !== seq) return
      setNotice({ tone: 'ok', text: 'Approved' })
      onChanged()
    } catch {
      if (activeIdRef.current !== targetId || loadSeqRef.current !== seq) return
      setNotice({ tone: 'error', text: 'Could not reach the posting bot.' })
    } finally {
      if (activeIdRef.current === targetId && loadSeqRef.current === seq) {
        approveBusyRef.current = false
        setApprovingRow(null)
      }
    }
  }

  return (
    <section className="ux-detail-panel" aria-label="What the brief asks">
      <h3>What the brief asks</h3>
      {remoteOnly && (
        <p className="dk-ap-locked">
          Read-only here. Approve brief rows on the bot computer.
        </p>
      )}
      <p
        className={
          notice
            ? `ux-panel-status ux-panel-status-${notice.tone}`
            : 'dk-hide'
        }
        role="status"
        aria-live="polite"
      >
        {notice?.text ?? ''}
      </p>
      {loading && <p className="ux-brief-note">Reading the brief...</p>}
      {!loading && loadError && <p className="ux-panel-status ux-panel-status-error">{loadError}</p>}
      {!loading && !loadError && !brief && (
        <p className="ux-brief-note">
          {remoteOnly ? 'Brief details are not in this snapshot yet.' : 'No brief read yet.'}
        </p>
      )}
      {!loading && brief && groups.length === 0 && (
        <p className="ux-brief-note">Nothing extra in this brief.</p>
      )}
      {groups.length > 0 && (
        <div className="ux-brief-groups">
          {groups.map((group) => (
            <div key={group.key} className={`ux-brief-group ux-brief-group-${group.tone}`}>
              <h4>{group.title}</h4>
              <ul className="ux-brief-list">
                {group.items.map((item) => {
                  const hasMore = Boolean(item.text && item.text.trim() !== item.summary.trim())
                  const approvingThis = approvingRow === item.row
                  const canApprove = !remoteOnly && Boolean(brief?.revision) && approvingRow === null
                  return (
                    <li key={`${group.key}:${item.row}`} className="ux-brief-item">
                      <div className="ux-brief-row-top">
                        <div className="ux-brief-main">
                          <div className="ux-brief-copy">
                            <span className="ux-brief-summary">{item.summary}</span>
                            {item.platform && (
                              <span className="ux-brief-plat">{platformName(item.platform)}</span>
                            )}
                          </div>
                          {hasMore && (
                            <details className="ux-brief-full">
                              <summary>Full text</summary>
                              <p>{item.text}</p>
                            </details>
                          )}
                        </div>
                        {item.approvable && (
                          <Btn
                            type="button"
                            icon="check"
                            disabled={!canApprove}
                            onClick={() => void handleApprove(item.row)}
                          >
                            {approvingThis ? 'Approving...' : 'Approve'}
                          </Btn>
                        )}
                      </div>
                    </li>
                  )
                })}
              </ul>
            </div>
          ))}
        </div>
      )}
    </section>
  )
}
