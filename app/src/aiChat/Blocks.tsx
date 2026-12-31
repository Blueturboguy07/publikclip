// The typed components. Each draws from the data by reference (CHAT-3); none takes a number from the model.
import { useState } from 'react'
import { openUrl } from '@tauri-apps/plugin-opener'
import { sourceName } from '../desk/campaigns'
import type { CampaignRow } from '../desk/campaigns'
import { isPosted } from '../desk/clips'
import { fmtAge, fmtCount, fmtDay, fmtRate, fmtUsd, plural, STATE_WORDS } from '../desk/model'
import type { Post } from '../desk/model'
import { Btn, Icon, Meter, platformIcon, Thumb } from '../desk/ui'
import { actionFor, campaignIds, campaignOffers, clipOffers, offersFor } from './actions'
import type { Deps, Offer } from './actions'
import { plain } from './check'
import { blockersOf, filterClips, filterRows, findAccount, findCampaigns, healthOf, isLink, viewsByDay } from './data'
import type { ChatData } from './data'
import { evidenceOf } from './settle'
import type { JobSummary } from '../types'
import type { ActionState, Block } from './types'

export interface BlockContext {
  data: ChatData
  /** this app's jobs, to settle a clipping tap */
  jobs: JobSummary[]
  deps: Deps
  actions: Record<string, ActionState>
  act: (offer: Offer) => void
  say: (text: string) => void
  busy: boolean
  /** set for the opening overview when the bot could not be read */
  down?: { why: string; retry: () => void }
}

const Unknown = () => <span className="dk-none">Unknown</span>
const usd = (v: number | null | undefined) => (v === null || v === undefined ? <Unknown /> : fmtUsd(v))
const count = (v: number | null | undefined) => (v === null || v === undefined ? <Unknown /> : fmtCount(v))
const Missing = ({ children }: { children: string }) => <p className="aic-missing">{children}</p>

function Card({ type, title, aside, children }: { type: string; title: string; aside?: React.ReactNode; children: React.ReactNode }) {
  return (
    <section className="aic-card" data-block={type} aria-label={title}>
      <header className="aic-card-head">
        <h3>{title}</h3>
        {aside}
      </header>
      {children}
    </section>
  )
}

function Stat({ label, value, note }: { label: string; value: React.ReactNode; note?: React.ReactNode }) {
  return (
    <div className="aic-stat">
      <span className="aic-label">{label}</span>
      <strong>{value}</strong>
      {note && <small>{note}</small>}
    </div>
  )
}

function Buttons({ offers, ctx }: { offers: Offer[]; ctx: BlockContext }) {
  if (!offers.length) return null
  return (
    <div className="aic-acts">
      {offers.map((o) => {
        const state = actionFor(o, ctx.actions)
        return (
          <Btn key={`${o.key}:${o.label}`} data-action={o.kind} icon={o.icon} main={o.main} disabled={Boolean(state)} onClick={() => ctx.act(o)}>
            {state?.status === 'running' ? 'Working' : o.label}
          </Btn>
        )
      })}
    </div>
  )
}

/** what a button did, kept even when the button itself no longer applies */
function Notes({ suffix, ctx }: { suffix: string | string[]; ctx: BlockContext }) {
  const ids = [suffix].flat()
  const notes = Object.entries(ctx.actions).filter(([k, v]) => ids.includes(k.slice(k.indexOf(':') + 1)) && v.note)
  return (
    <>
      {notes.map(([k, v]) => (
        <p key={k} className={`aic-note aic-note-${v.status}`} role="status">
          <Icon name={v.status === 'done' ? 'check' : 'alert'} />
          {v.note}
          {v.status === 'unknown' && ` ${evidenceOf(k, v, ctx.data, ctx.jobs).known ?? ''}`}
        </p>
      ))}
    </>
  )
}

const HEALTH_ICON = { good: 'check', low: 'alert', bad: 'alert', unknown: 'eye' } as const

function Health({ account, ctx }: { account?: string; ctx: BlockContext }) {
  const list = healthOf(ctx.data, account)
  return (
    <Card type="health" title="Account health">
      {!list.length && <Missing>{account ? 'No account by that name.' : 'No account is connected yet.'}</Missing>}
      <ul className="aic-list">
        {list.map((h) => {
          const top = Math.max(1, ...h.recent)
          return (
            <li key={h.id} className="aic-health">
              <Icon name={platformIcon(h.platform)} />
              <div>
                <strong>{h.name}</strong>
                <small>{h.views === null ? 'Views unknown' : `${fmtCount(h.views)} views`}</small>
              </div>
              <div className="aic-spark" aria-label={h.recent.length ? `Recent views: ${h.recent.join(', ')}` : 'No recent views read'} role="img">
                {h.recent.slice(-12).map((v, i) => (
                  <i key={i} style={{ height: `${Math.max(8, (v / top) * 100)}%` }} />
                ))}
              </div>
              <span className={`aic-chip aic-chip-${h.state}`}>
                <Icon name={HEALTH_ICON[h.state]} />
                {h.words}
              </span>
              {h.reason && <p>{h.reason}</p>}
            </li>
          )
        })}
      </ul>
    </Card>
  )
}

function Money({ ctx }: { ctx: BlockContext }) {
  const m = ctx.data.desk?.money
  if (!m) return <Card type="money" title="Money"><Missing>{ctx.data.problem ?? 'The bot has not been read yet.'}</Missing></Card>
  const rows = [
    { label: 'Paid out', v: m.paid },
    { label: 'Approved', v: m.approved },
    { label: 'Pending', v: m.pending },
    { label: 'Estimate', v: m.estimate }
  ]
  const top = Math.max(1, ...rows.map((r) => r.v ?? 0))
  return (
    <Card type="money" title="Money" aside={<small>{m.at ? `Marketplaces read ${fmtAge(m.at, ctx.data.now)}` : 'Read time unknown'}</small>}>
      <ul className="aic-bars">
        {rows.map((r) => (
          <li key={r.label} className={r.label === 'Estimate' ? 'aic-bar-guess' : ''}>
            <span className="aic-label">{r.label}</span>
            <span className="aic-bar"><i style={{ width: `${((r.v ?? 0) / top) * 100}%` }} /></span>
            <strong>{usd(r.v)}</strong>
          </li>
        ))}
      </ul>
      <p className="aic-fine">These four are separate figures and are never added together. The estimate is not money owed.</p>
    </Card>
  )
}

function Overview({ ctx }: { ctx: BlockContext }) {
  const { data } = ctx
  const d = data.desk
  if (ctx.down) {
    return (
      <Card type="overview" title="Today">
        <Missing>{ctx.down.why}</Missing>
        <div className="aic-acts"><Btn icon="refresh" onClick={ctx.down.retry}>Try again</Btn></div>
      </Card>
    )
  }
  if (!d) {
    return (
      <Card type="overview" title="Today">
        <Missing>{data.problem ?? 'The bot has not been read yet, so there is nothing to report.'}</Missing>
      </Card>
    )
  }
  const posted = data.posts.filter(isPosted)
  const day = posted.filter((p) => p.postedAt && data.now - Date.parse(p.postedAt) < 86_400_000)
  const latest = [...posted].sort((a, b) => (Date.parse(b.postedAt ?? '') || 0) - (Date.parse(a.postedAt ?? '') || 0)).slice(0, 4)
  const health = healthOf(data)
  const troubled = health.filter((h) => h.state === 'bad' || h.state === 'low').length
  const unread = health.filter((h) => h.state === 'unknown').length
  return (
    <Card type="overview" title="Today" aside={<small>{d.at ? `Read ${fmtAge(d.at, data.now)}` : 'Read time unknown'}{d.stale ? ', old' : ''}</small>}>
      <div className="aic-stats">
        <Stat label="Posted in 24 h" value={day.length} note={`${plural(posted.length, 'post')} listed`} />
        <Stat label="Views" value={count(d.views.total)} note={d.views.read !== null && d.views.posts !== null && d.views.read < d.views.posts ? `${d.views.read} of ${d.views.posts} posts read` : undefined} />
        <Stat label="Approved" value={usd(d.money.approved)} note={<>Paid {usd(d.money.paid)}, pending {usd(d.money.pending)}</>} />
        <Stat label="Accounts" value={health.length ? `${health.length - troubled - unread}/${health.length}` : 0} note={[troubled ? `${troubled} need a look` : '', unread ? `reach unknown for ${unread}` : ''].filter(Boolean).join(', ') || (health.length ? 'None flagged' : 'None connected')} />
      </div>
      <div className="aic-needs">
        <span className="aic-label">Needs you</span>
        {d.needs.length === 0 && <p>{d.needsKnown ? 'Nothing right now.' : 'The bot does not say.'}</p>}
        <ul className="aic-list">
          {d.needs.slice(0, 4).map((n) => (
            <li key={n.id}>
              <Icon name="alert" />
              <span><strong>{n.title}</strong>{n.act && <small>{n.act}</small>}</span>
            </li>
          ))}
        </ul>
        {d.needs.length > 4 && <small>{d.needs.length - 4} more on Home</small>}
      </div>
      {latest.length > 0 && <Grid posts={latest} ctx={ctx} actions={false} />}
    </Card>
  )
}

const state = (p: Post) => (p.state in STATE_WORDS ? STATE_WORDS[p.state as keyof typeof STATE_WORDS] : p.state)

function Grid({ posts, ctx, actions }: { posts: Post[]; ctx: BlockContext; actions: boolean }) {
  return (
    <ul className="aic-grid">
      {posts.map((p) => (
        <li key={p.id}>
          <Thumb src={p.thumb} fallbacks={p.thumbFallbacks} platform={p.platform} portrait />
          <strong title={p.title ?? undefined}>{p.title ?? 'Untitled clip'}</strong>
          <small>{[ctx.data.channels.find((c) => c.id === p.account)?.name ?? p.account, state(p)].filter(Boolean).join(', ')}</small>
          <small>
            {isPosted(p) ? (p.views === null ? 'Views unknown' : `${fmtCount(p.views)} views`) : p.campaign ?? ''}
            {isPosted(p) && p.postedAt ? `, ${fmtDay(p.postedAt, ctx.data.now)}` : ''}
          </small>
          {actions && (
            <>
              <Buttons offers={clipOffers(p.clipId ?? p.id, ctx.data, ctx.deps).slice(0, 1)} ctx={ctx} />
              <Notes suffix={p.clipId ?? p.id} ctx={ctx} />
            </>
          )}
        </li>
      ))}
    </ul>
  )
}

const STANDING = { works: 'Working', joined: 'Joined', skipped: 'Skipped', open: 'Not joined', closed: 'Closed' } as const

const daysLeft = (iso: string, now: number) => Math.ceil((Date.parse(iso) - now) / 86_400_000)

function Ends({ row, now }: { row: CampaignRow; now: number }) {
  if (!row.endsAt || !Number.isFinite(Date.parse(row.endsAt))) return <Unknown />
  const left = daysLeft(row.endsAt, now)
  return (
    <>
      {new Date(row.endsAt).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })}
      <small>{left < 0 ? 'Ended' : left === 0 ? 'Ends today' : `${plural(left, 'day')} left`}</small>
    </>
  )
}

function Score({ row }: { row: CampaignRow }) {
  const score = row.app?.score
  const w = row.worth
  return (
    <div className="aic-score">
      <Stat label="Bot score" value={typeof score === 'number' ? score.toFixed(1) : <Unknown />} />
      <Stat label="Expected per clip" value={w ? fmtUsd(w.usd) : usd(row.expected)} note={w?.paid !== null && w?.paid !== undefined ? `${w.paid} of 100 clips get paid` : undefined} />
      <Stat label="Bot's call" value={w ? <span className={`aic-call aic-call-${w.state}`}>{{ keep: 'Keep', test: 'Test', wait: 'Wait', drop: 'Drop' }[w.state]}</span> : <Unknown />} note={w?.reason || undefined} />
    </div>
  )
}

function Progress({ row, data }: { row: CampaignRow; data: ChatData }) {
  const joined = row.standing === 'works' || row.standing === 'joined'
  const made = (row.ready ?? 0) + (row.posted ?? 0) > 0
  const steps = [
    { label: 'Joined', done: joined },
    { label: made ? `${plural((row.ready ?? 0) + (row.posted ?? 0), 'clip')} made` : 'Clips made', done: made },
    { label: row.posted ? `${row.posted} posted` : 'Posted', done: (row.posted ?? 0) > 0 }
  ]
  const next = steps.findIndex((s) => !s.done)
  return <Steps items={steps.map((s, i) => ({ label: s.label, state: s.done ? 'done' : i === next ? (blockersOf(row, data).length ? 'blocked' : 'now') : 'todo' }))} />
}

function Steps({ items }: { items: { label: string; state: 'done' | 'now' | 'todo' | 'blocked' }[] }) {
  const word = { done: 'Done', now: 'Next', todo: 'Later', blocked: 'Blocked' }
  return (
    <ol className="aic-steps">
      {items.map((s, i) => (
        <li key={i} className={`aic-step-${s.state}`}>
          <i aria-hidden="true">{s.state === 'done' ? <Icon name="check" /> : s.state === 'blocked' ? <Icon name="close" /> : i + 1}</i>
          <span>{s.label}<small>{word[s.state]}</small></span>
        </li>
      ))}
    </ol>
  )
}

function Campaign({ query, ctx }: { query: string; ctx: BlockContext }) {
  const [open, setOpen] = useState(false)
  const found = findCampaigns(query, ctx.data)
  if (!found.length) {
    return (
      <Card type="campaign" title="Campaign">
        <Missing>The bot has no campaign by that name or link.</Missing>
        {isLink(query) && <Buttons offers={offersFor({ type: 'action', action: 'add_campaign' }, ctx.data, ctx.deps)} ctx={ctx} />}
      </Card>
    )
  }
  if (found.length > 1) return <List type="campaign" title="Several match" rows={found.slice(0, 6)} ctx={ctx} />
  const row = found[0]
  const why = blockersOf(row, ctx.data)
  const rules = row.rules ?? row.app?.brief_summary ?? null
  const tokens = [...(row.app?.required_tags ?? []), ...(row.app?.required_mentions ?? [])]
  const name = (id: string) => ctx.data.channels.find((c) => c.id === id)?.name ?? id
  const url = row.url
  return (
    <Card type="campaign" title={row.title} aside={<span className={`aic-chip aic-chip-${row.standing}`}>{sourceName(row.source)}, {STANDING[row.standing]}</span>}>
      <Score row={row} />
      {why.length > 0 ? (
        <ul className="aic-list aic-blockers">
          {why.map((w) => <li key={w}><Icon name="alert" /><span>{w}</span></li>)}
        </ul>
      ) : (
        <p className="aic-clear"><Icon name="check" />{row.noPay ? `No pay expected: ${row.noPay}` : 'The bot names nothing that blocks it.'}</p>
      )}
      <div className="aic-facts">
        <Stat label="Pay per 1,000 views" value={row.rates.some((r) => r.usd !== null) ? row.rates.filter((r) => r.usd !== null).map((r) => <span key={r.platform} className="aic-rate"><Icon name={platformIcon(r.platform)} />{fmtRate(r.usd)}</span>) : <Unknown />} note={row.maxPayout !== null ? `Up to ${fmtUsd(row.maxPayout)} a clip` : undefined} />
        <Stat label="Budget left" value={usd(row.budgetLeft)} note={row.budgetLeft !== null && row.budgetTotal ? <><Meter part={row.budgetLeft / row.budgetTotal} />of {fmtUsd(row.budgetTotal)}</> : undefined} />
        <Stat label="Ends" value={<Ends row={row} now={ctx.data.now} />} />
      </div>
      <div className="aic-rules">
        <span className="aic-label">Required rules</span>
        {!rules && !tokens.length && !row.ruleLinks.length && <p className="dk-none">Unknown: the bot has not read any.</p>}
        {tokens.length > 0 && <p>{tokens.map((t) => <span key={t} className="aic-tag">{t}</span>)}</p>}
        {rules && <p className={open ? '' : 'aic-clamp'}>{rules}</p>}
        <div className="aic-acts">
          {rules && rules.length > 160 && <Btn icon="eye" aria-expanded={open} onClick={() => setOpen((v) => !v)}>{open ? 'Less' : 'All rules'}</Btn>}
          {url && /^https:\/\//.test(url) && <Btn icon="open" onClick={() => void openUrl(url).catch(() => undefined)}>Open page</Btn>}
        </div>
        {row.ruleLinks.some((l) => !l.read) && <p className="aic-fine">A linked rules page has not been read.</p>}
      </div>
      <div className="aic-scroll">
        {row.accounts.length === 0 ? (
          <p className="aic-missing">No account fit is known for this campaign.</p>
        ) : (
          <table className="aic-table">
            <thead><tr><th>Account</th><th>Per clip</th><th>Ready</th><th>Fit</th></tr></thead>
            <tbody>
              {row.accounts.map((a) => (
                <tr key={a.account}>
                  <th scope="row"><Icon name={platformIcon(a.platform)} />{name(a.account)}</th>
                  <td>{usd(a.usd)}</td>
                  <td>{count(a.ready)}</td>
                  <td>{a.blocked.length ? <span className="aic-bad">{a.blocked.join('. ')}</span> : <span className="aic-good">Fits</span>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
      <Progress row={row} data={ctx.data} />
      <Buttons offers={campaignOffers(row, ctx.data, ctx.deps)} ctx={ctx} />
      <Notes suffix={campaignIds(row)} ctx={ctx} />
    </Card>
  )
}

function List({ type, title, rows, ctx }: { type: string; title: string; rows: CampaignRow[]; ctx: BlockContext }) {
  return (
    <Card type={type} title={title}>
      {!rows.length && <Missing>No campaign to show. Scan on the Campaigns screen to find some.</Missing>}
      <ul className="aic-list aic-campaigns">
        {rows.slice(0, 8).map((r) => (
          <li key={r.id}>
            <div>
              <strong>{r.title}</strong>
              <small>{sourceName(r.source)}, {STANDING[r.standing]}{blockersOf(r, ctx.data).length ? `, ${blockersOf(r, ctx.data)[0]}` : ''}</small>
            </div>
            <span>{r.rates[0]?.usd != null ? `${fmtRate(r.rates[0].usd)} /1k` : <Unknown />}</span>
            <span>{r.budgetLeft === null ? <Unknown /> : `${fmtUsd(r.budgetLeft)} left`}</span>
            <Btn icon="target" disabled={ctx.busy} aria-label={`Run ${r.title}`} onClick={() => ctx.say(`Run ${r.title}`)}>Run</Btn>
          </li>
        ))}
      </ul>
      {rows.length > 8 && <p className="aic-fine">{rows.length - 8} more on the Campaigns screen.</p>}
    </Card>
  )
}

function Compare({ ids, ctx }: { ids: string[]; ctx: BlockContext }) {
  const missing: string[] = []
  const rows: CampaignRow[] = []
  const seen = new Set<string>()
  for (const q of ids) {
    const found = findCampaigns(q, ctx.data)
    if (!found.length) {
      missing.push(q)
    } else if (!seen.has(found[0].id)) {
      seen.add(found[0].id)
      rows.push(found[0])
    }
  }
  if (!rows.length) return <Card type="compare" title="Compare"><Missing>Those campaigns were not found.</Missing></Card>
  if (rows.length < 2 && !missing.length) return <Card type="compare" title="Compare"><Missing>There are not two known campaigns to compare.</Missing></Card>
  const lines: { label: string; num: (r: CampaignRow) => number | null; show: (r: CampaignRow) => React.ReactNode }[] = [
    { label: 'Bot score', num: (r) => r.app?.score ?? null, show: (r) => (r.app ? r.app.score.toFixed(1) : <Unknown />) },
    { label: 'Per clip', num: (r) => r.worth?.usd ?? r.expected, show: (r) => usd(r.worth?.usd ?? r.expected) },
    { label: 'Pay /1k', num: (r) => r.rates[0]?.usd ?? null, show: (r) => (r.rates[0]?.usd != null ? fmtRate(r.rates[0].usd) : <Unknown />) },
    { label: 'Budget left', num: (r) => r.budgetLeft, show: (r) => usd(r.budgetLeft) },
    { label: 'Ends', num: () => null, show: (r) => <Ends row={r} now={ctx.data.now} /> },
    { label: 'Blocked by', num: () => null, show: (r) => (blockersOf(r, ctx.data).length ? <span className="aic-bad">{blockersOf(r, ctx.data).join('. ')}</span> : <span className="aic-good">Nothing named</span>) }
  ]
  return (
    <Card type="compare" title="Side by side">
      <div className="aic-scroll">
        <table className="aic-table">
          <thead>
            <tr>
              <th />
              {rows.map((r) => <th key={r.id} scope="col">{r.title}<small>{sourceName(r.source)}</small></th>)}
            </tr>
          </thead>
          <tbody>
            {lines.map((l) => {
              const values = rows.map(l.num).filter((v): v is number => v !== null)
              const best = values.length > 1 && new Set(values).size > 1 ? Math.max(...values) : null
              return (
                <tr key={l.label}>
                  <th scope="row">{l.label}</th>
                  {rows.map((r) => <td key={r.id} className={best !== null && l.num(r) === best ? 'aic-best' : ''}>{l.show(r)}{best !== null && l.num(r) === best && <small>Best</small>}</td>)}
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
      {missing.length > 0 && <Missing>{`Not found: ${missing.map((q) => plain(q, 80)).join(', ')}.`}</Missing>}
      <div className="aic-acts">
        {rows.map((r) => <Btn key={r.id} icon="target" disabled={ctx.busy} onClick={() => ctx.say(`Run ${r.title}`)}>Run {r.title.length > 24 ? `${r.title.slice(0, 23)}…` : r.title}</Btn>)}
      </div>
    </Card>
  )
}

function Views({ account, days, ctx }: { account?: string; days: number; ctx: BlockContext }) {
  if (account && !findAccount(account, ctx.data)) {
    return (
      <Card type="views" title={`Views, last ${days} days`} aside={<small>{account}</small>}>
        <Missing>Account not found.</Missing>
      </Card>
    )
  }
  const series = viewsByDay(ctx.data, account, days)
  const total = series.reduce((n, d) => n + d.views, 0)
  const posts = series.reduce((n, d) => n + d.posts, 0)
  const unread = series.reduce((n, d) => n + d.unread, 0)
  const top = Math.max(1, ...series.map((d) => d.views))
  const who = account ? healthOf(ctx.data, account)[0]?.name ?? account : 'All accounts'
  const date = (t: number) => new Date(t).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
  return (
    <Card type="views" title={`Views, last ${days} days`} aside={<small>{who}</small>}>
      {posts === 0 ? (
        <Missing>No post is listed in this time.</Missing>
      ) : (
        <>
          <div className="aic-stats">
            <Stat label="Views now" value={posts === unread ? <Unknown /> : fmtCount(total)} note={`${plural(posts, 'post')}${unread ? `, ${unread} without a reading` : ''}`} />
          </div>
          <div className="aic-chart" role="img" aria-label={series.map((d) => `${date(d.day)}: ${d.posts - d.unread ? d.views : d.posts ? 'unknown' : 'no posts'}`).join(', ')}>
            {series.map((d) => (
              <div key={d.day} title={`${date(d.day)}: ${fmtCount(d.views)} views, ${plural(d.posts, 'post')}`}>
                {days <= 14 && <small>{d.posts - d.unread > 0 ? fmtCount(d.views) : d.posts ? '?' : ''}</small>}
                <i style={{ height: `${(d.views / top) * 100}%` }} />
              </div>
            ))}
          </div>
          <div className="aic-axis"><span>{date(series[0].day)}</span><span>Today</span></div>
          <p className="aic-fine">Each bar is the views, as last read, of the posts that went up that day.</p>
        </>
      )}
    </Card>
  )
}

export function BlockView({ block, ctx }: { block: Block; ctx: BlockContext }) {
  switch (block.type) {
    case 'text':
      return <p className="aic-text" data-block="text">{block.text}</p>
    case 'overview':
      return <Overview ctx={ctx} />
    case 'money':
      return <Money ctx={ctx} />
    case 'health':
      return <Health account={block.account} ctx={ctx} />
    case 'campaign':
      return <Campaign query={block.campaign} ctx={ctx} />
    case 'campaign_list':
      return <List type="campaign_list" title={block.filter === 'joined' ? 'Your campaigns' : block.filter === 'open' ? 'Open to join' : 'Campaigns'} rows={filterRows(ctx.data, block.filter)} ctx={ctx} />
    case 'compare':
      return <Compare ids={block.campaigns} ctx={ctx} />
    case 'clips': {
      const list = filterClips(ctx.data, block)
      const emptyNote =
        block.campaign && !findCampaigns(block.campaign, ctx.data).length
          ? 'Campaign not found.'
          : block.account && !findAccount(block.account, ctx.data)
            ? 'Account not found.'
            : 'No clip matches.'
      return (
        <Card type="clips" title={block.state ? `${block.state[0].toUpperCase()}${block.state.slice(1)} clips` : 'Clips'} aside={<small>{plural(list.length, 'clip')}</small>}>
          {!list.length && <Missing>{emptyNote}</Missing>}
          {list.length > 0 && <Grid posts={list.slice(0, 8)} ctx={ctx} actions />}
        </Card>
      )
    }
    case 'views':
      return <Views account={block.account} days={block.days ?? 7} ctx={ctx} />
    case 'steps':
      return <div data-block="steps"><Steps items={block.items} /></div>
    case 'choices':
      return (
        <div className="aic-acts" data-block="choices">
          {block.options.map((o, i) => <Btn key={i} icon="send" disabled={ctx.busy} title={o.say} onClick={() => ctx.say(o.say)}>{o.label}</Btn>)}
        </div>
      )
    case 'action': {
      const offers = offersFor(block, ctx.data, ctx.deps)
      const matches = block.campaign ? findCampaigns(block.campaign, ctx.data) : []
      const row = matches.length === 1 ? matches[0] : undefined
      const post = block.clip ? ctx.data.posts.find((p) => p.clipId === block.clip || p.id === block.clip) : undefined
      const about = row?.title ?? post?.title ?? null
      const suffix = row ? campaignIds(row) : block.clip ? [block.clip] : []
      const ran = suffix.some((id) => ctx.actions[`${block.action}:${id}`])
      if (!offers.length && !ran) {
        const missing =
          block.campaign && !matches.length
            ? 'Campaign not found.'
            : block.clip && !post
              ? 'Clip not found.'
              : block.account && !findAccount(block.account, ctx.data)
                ? 'Account not found.'
                : 'That action does not apply right now.'
        return <p className="aic-missing" data-block="text">{missing}</p>
      }
      return (
        <div className="aic-confirm" data-block="action">
          {about && <p><strong>{about}</strong></p>}
          <Buttons offers={offers} ctx={ctx} />
          <Notes suffix={suffix} ctx={ctx} />
        </div>
      )
    }
  }
}
