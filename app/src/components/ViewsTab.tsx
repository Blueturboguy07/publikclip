import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { refreshOtherComputer } from '../accounts/useBotApp'
import { accountName } from '../desk/accounts'
import { fmtAge, fmtCount, fmtDay, fmtUsd, plural } from '../desk/model'
import { ReachDetails, ReachMark, reachLabel, reachViews } from '../desk/reach'
import { openLink } from '../desk/source'
import type { ViewsAccountSummary, ViewsRefreshResponse, ViewsRefreshState, ViewsRow, ViewsSort } from '../desk/types'
import { Icon, platformIcon } from '../desk/ui'
import type { DeskFeed } from '../desk/useDesk'
import {
  fallbackViewsFromStatus,
  formatEngagement,
  formatRowEarnings,
  formatViewsDelta,
  groupRowsByAccount,
  loadViewsPrefs,
  mergeComputerViews,
  mergeRefreshIntoRows,
  otherComputerViews,
  saveViewsPrefs,
  sortViewsRows,
  summarizeViewsRows,
  viewsRowKey,
  VIEWS_SORTS
} from '../desk/views'
import { viewsList, viewsRefresh, viewsRefreshStatus } from '../editor/bridge'
import './views.css'

const PAGE_LIMIT = 200
const POLL_MS = 450

function refreshSummaryText(r: ViewsRefreshState | null): string | null {
  if (!r) return null
  if (r.running) {
    const prog = r.total > 0 ? `${fmtCount(r.checked)} of ${fmtCount(r.total)}` : `${fmtCount(r.checked)}`
    return `Reading public counts (${prog} checked, ${fmtCount(r.updated)} updated)...`
  }
  if (r.message) return r.message
  if (!r.finished_at) return null
  const parts: string[] = []
  if (r.updated > 0) parts.push(`Updated ${fmtCount(r.updated)}`)
  if (r.skipped_fresh > 0) parts.push(`${fmtCount(r.skipped_fresh)} fresh (<5 min)`)
  if (r.offline > 0) parts.push(`${fmtCount(r.offline)} offline`)
  if (r.failed > 0) parts.push(`${fmtCount(r.failed)} could not be read`)
  if (parts.length === 0) return 'No posts needed a new reading.'
  return `${parts.join(', ')}.`
}

// Read every bot page before sorting or deduplicating across computers.
async function readLocalViews() {
  const rows: ViewsRow[] = []
  let accounts: ViewsAccountSummary[] = []
  let refresh: ViewsRefreshState | undefined
  let total: number | undefined
  for (;;) {
    const offset = rows.length
    const page = await viewsList({ account: null, offset, limit: PAGE_LIMIT, sort: 'newest' })
    if (!page.ok) return { error: page.error || 'Could not load posts.' }
    const incoming = page.posts ?? []
    if ((page.offset !== undefined && page.offset !== offset) || (page.has_more && incoming.length === 0)) {
      return { error: 'Could not load posts.' }
    }
    if (offset === 0) {
      accounts = page.accounts ?? []
      refresh = page.refresh
      total = page.total
    }
    rows.push(...incoming)
    if (total !== undefined && ((page.total !== undefined && page.total !== total) ||
      (page.has_more ? rows.length >= total : rows.length !== total))) {
      return { error: 'Could not load posts.' }
    }
    if (!page.has_more) return { data: { rows, accounts }, refresh }
  }
}

function refreshState(res: ViewsRefreshResponse): ViewsRefreshState {
  return {
    run_id: res.run_id ?? null,
    pid: res.pid ?? null,
    running: Boolean(res.running),
    account: res.account ?? null,
    started_at: res.started_at ?? null,
    updated_at: res.updated_at ?? null,
    finished_at: res.finished_at ?? null,
    total: res.total ?? 0,
    checked: res.checked ?? 0,
    updated: res.updated ?? 0,
    skipped_fresh: res.skipped_fresh ?? 0,
    failed: res.failed ?? 0,
    offline: res.offline ?? 0,
    stopped_reason: res.stopped_reason ?? null,
    message: res.message ?? null,
    results: res.results ?? {}
  }
}

/** The bot writes times as ISO stamps inside its sentence: show them as a normal date. */
const readErrorWords = (error: string) =>
  error.replace(/\d{4}-\d{2}-\d{2}T[\d:.]+(?:Z|[+-]\d{2}:\d{2})?/g, (stamp) => fmtDay(stamp))

export default function ViewsTab({ feed }: { feed: DeskFeed }) {
  const [prefs] = useState(loadViewsPrefs)
  const [selectedAccount, setAccount] = useState(prefs.account)
  const [sort, setSort] = useState<ViewsSort>(prefs.sort)
  const [local, setLocal] = useState<{ rows: ViewsRow[]; accounts: ViewsAccountSummary[] } | null>(null)
  const [shown, setShown] = useState(PAGE_LIMIT)
  const [loading, setLoading] = useState(true)
  const [listError, setListError] = useState<string | null>(null)
  const [refreshError, setRefreshError] = useState<string | null>(null)
  const [refresh, setRefresh] = useState<ViewsRefreshState | null>(null)
  const [startingRefresh, setStartingRefresh] = useState(false)
  const [lastUpdate, setLastUpdate] = useState(() => Date.now())
  const starting = useRef(false)
  const loadVersion = useRef(0)
  const now = Math.max(feed.now ?? lastUpdate, lastUpdate)

  const loadLocal = useCallback(async (includeRefresh = false) => {
    const version = ++loadVersion.current
    const result = await readLocalViews()
    if (version !== loadVersion.current) return
    if (result.data) {
      setLocal(result.data)
      if (includeRefresh && result.refresh) setRefresh(result.refresh)
    }
    setListError(result.error ?? null)
    setLoading(false)
    setLastUpdate(Date.now())
  }, [])

  useEffect(() => {
    void loadLocal(true)
    return () => { loadVersion.current++ }
  }, [loadLocal])

  const applyRefresh = useCallback((state: ViewsRefreshState) => {
    setLastUpdate(Date.now())
    setRefresh(state)
    setLocal((prev) => prev && { ...prev, rows: mergeRefreshIntoRows(prev.rows, state.results) })
  }, [])

  const readDesk = feed.read
  useEffect(() => {
    if (!refresh?.running) return
    let cancelled = false
    let timer: ReturnType<typeof setTimeout>
    const tick = async () => {
      const status = await viewsRefreshStatus()
      if (cancelled) return
      if (status.ok) {
        applyRefresh(refreshState(status))
        if (!status.running) {
          // Keep the live readings visible until the authoritative list arrives.
          void loadLocal()
          readDesk?.()
          return
        }
      }
      timer = setTimeout(() => void tick(), POLL_MS)
    }
    timer = setTimeout(() => void tick(), POLL_MS)
    return () => {
      cancelled = true
      clearTimeout(timer)
    }
  }, [refresh?.running, applyRefresh, loadLocal, readDesk])

  const running = Boolean(refresh?.running)
  const localStatus = feed.localStatus === undefined ? feed.status : feed.localStatus
  const fallback = useMemo(() => fallbackViewsFromStatus(localStatus), [localStatus])
  const remote = useMemo(() => otherComputerViews(feed.otherComputer), [feed.otherComputer])
  const localRows = local?.rows ?? fallback.rows
  const allRows = useMemo(() => mergeComputerViews(localRows, remote.rows), [localRows, remote.rows])

  const localAccounts = local?.accounts ?? fallback.accounts
  const accountGroups = useMemo(() => {
    const byId = new Map(localAccounts.map((a) => [a.account, { summary: { ...a, ...summarizeViewsRows([]) }, rows: [] as ViewsRow[] }]))
    for (const group of groupRowsByAccount(allRows, localAccounts)) byId.set(group.summary.account, group)
    return byId
  }, [allRows, localAccounts])
  const accounts = useMemo(
    () => [...accountGroups.values()].map((g) => g.summary).sort((a, b) => a.account.toLowerCase().localeCompare(b.account.toLowerCase())),
    [accountGroups]
  )
  const selectedGroup = selectedAccount === null ? undefined : accountGroups.get(selectedAccount)
  const account = selectedGroup?.summary.account ?? null
  useEffect(() => {
    if (selectedAccount !== null && !account && !loading && !feed.reading && feed.otherComputer !== null) {
      setAccount(null)
    }
  }, [selectedAccount, account, loading, feed.reading, feed.otherComputer])

  useEffect(() => {
    saveViewsPrefs(selectedAccount, sort)
    setShown(PAGE_LIMIT)
  }, [selectedAccount, sort])

  const allTotals = useMemo(() => summarizeViewsRows(allRows), [allRows])
  const matches = useMemo(() => sortViewsRows(selectedGroup?.rows ?? allRows, sort), [selectedGroup, allRows, sort])
  const listedTotals = selectedGroup?.summary ?? allTotals
  const unlisted = account === null ? remote.unlisted : null
  const displayTotals = {
    posts: unlisted && unlisted.posts === null && listedTotals.posts === 0 ? null : listedTotals.posts + (unlisted?.posts ?? 0),
    views_read: listedTotals.views_read + (unlisted?.views_read ?? 0),
    views: listedTotals.views + (unlisted?.views ?? 0),
    views_at: listedTotals.views_at && unlisted?.views_at
      ? [listedTotals.views_at, unlisted.views_at].sort()[1]
      : listedTotals.views_at ?? unlisted?.views_at,
    earnings_usd: Math.round((listedTotals.earnings_usd + (unlisted?.earnings_usd ?? 0)) * 100) / 100
  }
  const totalCount = matches.length
  const rows = matches.slice(0, shown)
  const grouped = account === null && sort === 'account' ? groupRowsByAccount(rows, accounts) : null
  const allViewsKnown = allTotals.views_read > 0 || remote.unlisted?.views != null ||
    (local !== null && allRows.length === 0 && !remote.unlisted)
  const knownEmpty = local !== null && !unlisted && totalCount === 0
  const viewsKnown = displayTotals.views_read > 0 || unlisted?.views != null
  const knownEarnings = unlisted?.earnings_usd != null || matches.some((r) => r.earned_usd != null)
  const accountLabel = (a: ViewsAccountSummary) => {
    const other = feed.otherComputer?.configured ? feed.otherComputer.accounts.find((r) => r.id === a.account) : undefined
    return accountName(a.account, feed.status, other ?? (a.handle === a.account ? undefined : a))
  }

  const reachOf = (id: string) =>
    localStatus?.accounts?.find((a) => a.account === id)?.reach ??
    feed.status?.accounts?.find((a) => a.account === id)?.reach ??
    (feed.otherComputer?.configured ? feed.otherComputer.accounts.find((a) => a.id === id)?.reach : undefined)

  // Refresh both sources on the same click. Local worker results only update local rows.
  const handleRefresh = async () => {
    if (starting.current || running || loading) return
    loadVersion.current++
    starting.current = true
    setStartingRefresh(true)
    setRefreshError(null)
    setRefresh(null) // the last run's message must not stand next to this run's
    const remoteRead = feed.otherComputer?.configured === false ? null : refreshOtherComputer(true)
    try {
      const res = await viewsRefresh(null)
      if (!res.ok) {
        setRefreshError(res.error || 'Could not start refresh.')
        if (!local) await loadLocal()
      } else {
        const next = refreshState({ ...res, running: res.running ?? true })
        applyRefresh(next)
        if (!next.running) {
          await loadLocal()
          readDesk?.()
        }
      }
    } finally {
      await remoteRead
      starting.current = false
      setStartingRefresh(false)
    }
  }

  const isRefreshing = startingRefresh || running
  const loadError = refreshError || (!localStatus && allRows.length === 0 && !remote.unlisted ? listError : null)
  const remoteOffline = feed.otherComputer?.configured && feed.otherComputer.offline

  const notice = refreshSummaryText(refresh)
  const isWarn = Boolean(
    refresh && !refresh.running && (refresh.stopped_reason === 'blocked' || refresh.stopped_reason === 'error' || refresh.failed > 0)
  )

  const renderRow = (r: ViewsRow) => {
    const earns = formatRowEarnings(r)
    const eng = formatEngagement(r)
    const delta = formatViewsDelta(r.views_delta)
    const labelTitle = r.title || r.campaign || r.url || 'Clip'
    const readStamp = r.views_at
    const handleText = r.handle ? `@${r.handle.replace(/^@+/, '')}` : r.account
    const handleOpen = () => openLink(r.url)
    return (
      <tr
        key={r.remote ? `remote:${viewsRowKey(r) ?? r.id}` : `local:${r.id}`}
        className={`vw-row${r.offline ? ' vw-row-offline' : ''}`}
        onClick={(e) => {
          if ((e.target as HTMLElement).closest('button, a')) return
          handleOpen()
        }}
      >
        <td>
          <span className="vw-acct-cell" title={`${handleText} (${r.platform})`}>
            <Icon name={platformIcon(r.platform)} />
            <span className="vw-acct-name">{handleText}</span>
          </span>
        </td>
        <td>
          <div className="vw-post-cell">
            {r.url.startsWith('https://') ? (
              <button
                type="button"
                className="vw-open-btn"
                title={`${labelTitle} (opens in browser)`}
                onClick={handleOpen}
              >
                {labelTitle}
              </button>
            ) : <span className="vw-open-btn" title={labelTitle}>{labelTitle}</span>}
            <div className="vw-post-sub">
              {r.campaign && (
                <span className="vw-camp" title={r.campaign}>
                  {r.campaign}
                </span>
              )}
              {!r.campaign && r.unpaid && <span className="vw-camp">Channel growth</span>}
              {r.offline && <span className="vw-badge vw-badge-offline">Taken offline</span>}
              {r.read_error && (
                <span className="vw-badge vw-badge-err" title={readErrorWords(r.read_error)}>
                  {readErrorWords(r.read_error)}
                </span>
              )}
            </div>
          </div>
        </td>
        <td className="vw-online" title={r.posted_at ? fmtDay(r.posted_at) : undefined}>
          {r.posted_at ? fmtAge(r.posted_at, now) : '-'}
        </td>
        <td className="vw-num">
          <div className="vw-views-main">{r.views !== null ? fmtCount(r.views) : '-'}</div>
          <div className="vw-views-sub">
            {delta && <span className={`vw-delta-${delta.tone}`}>{delta.text}</span>}
            <span title={readStamp ? fmtDay(readStamp, now) : undefined}>{readStamp ? fmtAge(readStamp, now) : 'Not read'}</span>
          </div>
        </td>
        <td className="vw-num">
          <span className="vw-likes">{r.likes !== null ? fmtCount(r.likes) : '-'}</span>
        </td>
        <td className="vw-num" title={eng.title}>
          <div className={`vw-eng-main vw-eng-${eng.tone}`}>{eng.text}</div>
          {eng.sub && <span className="vw-eng-sub">{eng.sub}</span>}
        </td>
        <td className="vw-num">
          <div className={`vw-earns-main vw-earns-${earns.tone}`}>{earns.text}</div>
          {earns.tag && <span className="vw-earns-tag">{earns.tag}</span>}
        </td>
      </tr>
    )
  }

  return (
    <section className="vw" aria-label="Views">
      <div className="vw-bar">
        <dl className="vw-metrics">
          <div className="vw-metric">
            <dt>Views</dt>
            <dd>{fmtCount(viewsKnown || knownEmpty ? displayTotals.views : null)}</dd>
            <dd className="vw-metric-sub">
              {displayTotals.posts === null || (totalCount === 0 && !unlisted && !knownEmpty) ? 'Unknown'
                : displayTotals.views_read < displayTotals.posts && (!unlisted || unlisted.views_read !== null)
                  ? `${fmtCount(displayTotals.views_read)} of ${plural(displayTotals.posts, 'post')} read`
                  : plural(displayTotals.posts, 'post')}
            </dd>
          </div>
          <div className="vw-metric">
            <dt>Earned</dt>
            <dd>{fmtUsd(knownEarnings || knownEmpty ? displayTotals.earnings_usd : null)}</dd>
            <dd className="vw-metric-sub">
              {displayTotals.views_at ? `Read ${fmtAge(displayTotals.views_at, now)}` : 'Not read yet'}
            </dd>
          </div>
        </dl>
        <div className="vw-actions">
          <button
            type="button"
            className="vw-refresh-btn"
            disabled={isRefreshing || loading || (allRows.length === 0 && !feed.otherComputer?.configured)}
            aria-busy={isRefreshing}
            onClick={() => void handleRefresh()}
          >
            <span className={isRefreshing ? 'vw-spin' : undefined} aria-hidden="true">
              <Icon name="refresh" />
            </span>
            {isRefreshing
              ? refresh && refresh.total > 0
                ? `Refreshing ${fmtCount(refresh.checked)}/${fmtCount(refresh.total)}...`
                : 'Refreshing...'
              : 'Refresh'}
          </button>
        </div>
      </div>

      {loadError && (
        <div className="vw-banner vw-banner-warn" role="alert">
          <span>{loadError}</span>
        </div>
      )}

      {remoteOffline && (
        <div className="vw-banner vw-banner-warn" role="status">
          Other computer unreachable{remote.rows.length > 0 || remote.unlisted ? '. Showing its last read.' : '.'}
        </div>
      )}

      {unlisted && <div className="vw-banner" role="status">Other computer posts are not listed.</div>}

      {notice && (
        <div
          className={`vw-banner${refresh?.running ? ' vw-banner-running' : isWarn ? ' vw-banner-warn' : ''}`}
          role={isWarn ? 'alert' : 'status'}
          aria-live="polite"
        >
          <span>{notice}</span>
        </div>
      )}

      {(accounts.length > 0 || rows.length > 0 || remote.unlisted) && (
        <div className="vw-controls">
          <div className="vw-accounts" role="group" aria-label="Filter by account">
            <button
              type="button"
              className="vw-pill"
              aria-pressed={account === null}
              onClick={() => setAccount(null)}
            >
              <span>All accounts</span>
              <span className="vw-pill-num">
                {fmtCount(allViewsKnown ? allTotals.views + (remote.unlisted?.views ?? 0) : null)}
                {(!remote.unlisted || remote.unlisted.posts !== null || allTotals.posts > 0) &&
                  ` (${fmtCount(allTotals.posts + (remote.unlisted?.posts ?? 0))})`}
              </span>
            </button>
            {accounts.map((a) => {
              const handle = accountLabel(a)
              const reach = reachOf(a.account)
              const views = fmtCount(a.views_read > 0 || a.posts === 0 ? a.views : null)
              const earnings = fmtUsd(a.posts === 0 || accountGroups.get(a.account)?.rows.some((r) => r.earned_usd != null)
                ? a.earnings_usd : null)
              return (
                <button
                  key={a.account}
                  type="button"
                  className="vw-pill"
                  aria-pressed={account === a.account}
                  onClick={() => setAccount(a.account)}
                  title={[`${handle}: ${views} views, ${earnings}`, reachLabel(reach), reachViews(reach)].filter(Boolean).join(' · ')}
                >
                  <Icon name={platformIcon(a.platform)} />
                  <span>{handle}</span>
                  <ReachMark reach={reach} />
                  <span className="vw-pill-num">
                    {views}
                    {a.earnings_usd > 0 ? ` · ${fmtUsd(a.earnings_usd)}` : ''}
                  </span>
                </button>
              )
            })}
          </div>

          {account !== null && <ReachDetails reach={reachOf(account)} />}

          <div className="vw-sort" role="group" aria-label="Sort posts">
            <span className="vw-sort-label">Sort</span>
            {VIEWS_SORTS.map((s) => (
              <button
                key={s.id}
                type="button"
                className="vw-sort-btn"
                aria-pressed={sort === s.id}
                onClick={() => setSort(s.id)}
              >
                {s.label}
              </button>
            ))}
          </div>
        </div>
      )}

      {loading && rows.length === 0 ? (
        <div className="dk-ghost" aria-busy="true" aria-label="Loading views" />
      ) : rows.length === 0 && (unlisted || loadError) ? null : rows.length === 0 ? (
        <div className="vw-empty">
          <h2>No posts online yet</h2>
          <p>
            {account
              ? 'This account has no posted clips yet. Pick All accounts to see other channels.'
              : 'Published posts will show here with their views, likes and earnings.'}
          </p>
        </div>
      ) : (
        <div className="vw-table-wrap">
          <table className="vw-table">
            <colgroup>
              <col className="vw-col-acct" />
              <col className="vw-col-post" />
              <col className="vw-col-online" />
              <col className="vw-col-views" />
              <col className="vw-col-likes" />
              <col className="vw-col-eng" />
              <col className="vw-col-earns" />
            </colgroup>
            <thead>
              <tr>
                <th scope="col">
                  <button type="button" className="vw-th-btn" aria-pressed={sort === 'account'} onClick={() => setSort('account')}>
                    Account
                  </button>
                </th>
                <th scope="col">Clip</th>
                <th scope="col">
                  <button type="button" className="vw-th-btn" aria-pressed={sort === 'newest'} onClick={() => setSort('newest')}>
                    Online
                  </button>
                </th>
                <th scope="col" className="vw-num">
                  <button type="button" className="vw-th-btn vw-th-num" aria-pressed={sort === 'views'} onClick={() => setSort('views')}>
                    Views
                  </button>
                </th>
                <th scope="col" className="vw-num">
                  <button type="button" className="vw-th-btn vw-th-num" aria-pressed={sort === 'likes'} onClick={() => setSort('likes')}>
                    Likes
                  </button>
                </th>
                <th scope="col" className="vw-num">
                  <button type="button" className="vw-th-btn vw-th-num" aria-pressed={sort === 'engagement'} onClick={() => setSort('engagement')}>
                    Ratio
                  </button>
                </th>
                <th scope="col" className="vw-num">
                  <button type="button" className="vw-th-btn vw-th-num" aria-pressed={sort === 'earnings'} onClick={() => setSort('earnings')}>
                    Earns
                  </button>
                </th>
              </tr>
            </thead>
            <tbody>
              {grouped
                ? grouped.map((g) => {
                    const full = accountGroups.get(g.summary.account) ?? g
                    const summary = full.summary
                    const gHandle = accountLabel(summary)
                    return (
                      <Fragment key={g.summary.account}>
                        <tr className="vw-group-row">
                          <td colSpan={3}>
                            <span className="vw-acct-cell">
                              <Icon name={platformIcon(g.summary.platform)} />
                              <span>{gHandle}</span>
                              <span className="vw-group-meta">{plural(summary.posts, 'post')}</span>
                            </span>
                          </td>
                          <td className="vw-num">
                            <span className="vw-group-meta">{fmtCount(summary.views_read > 0 ? summary.views : null)}</span>
                          </td>
                          <td className="vw-num" />
                          <td className="vw-num" />
                          <td className="vw-num">
                            <span className="vw-group-meta">{fmtUsd(full.rows.some((r) => r.earned_usd != null) ? summary.earnings_usd : null)}</span>
                          </td>
                        </tr>
                        {g.rows.map(renderRow)}
                      </Fragment>
                    )
                  })
                : rows.map(renderRow)}
            </tbody>
          </table>

          {shown < totalCount && (
            <div className="vw-footer">
              <span>
                Showing {fmtCount(rows.length)} of {fmtCount(totalCount)} posts
              </span>
              <button
                type="button"
                className="vw-more-btn"
                onClick={() => setShown((count) => count + PAGE_LIMIT)}
              >
                Load more
              </button>
            </div>
          )}
        </div>
      )}
    </section>
  )
}
