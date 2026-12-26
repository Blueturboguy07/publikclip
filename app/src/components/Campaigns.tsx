import { useEffect, useMemo, useState } from 'react'
import type { FormEvent } from 'react'
import { api } from '../api'
import { accountName } from '../desk/accounts'
import { byFigure, cutOff, campaignRows, sourceName, SOURCE_WORDS } from '../desk/campaigns'
import type { CampaignRow, OnAccount, Rate, Standing } from '../desk/campaigns'
import { ageMinutes, fmtAge, fmtCount, fmtDay, fmtGuess, fmtRate, fmtUsd, meter, plural } from '../desk/model'
import { openLink } from '../desk/source'
import { Btn, Fact, Icon, Meter, needWords, platformName, Sheet, Shell } from '../desk/ui'
import type { Go } from '../desk/ui'
import type { DeskFeed } from '../desk/useDesk'
import type { Market } from '../desk/useMarket'
import type { MarketplaceClipResult } from '../types'

/** Campaigns: what pays, from how many views, what is left, and why the bot leaves one out. */

interface Props {
  feed: DeskFeed
  market: Market
  go: Go
  /** the campaign a clip came from */
  find: string | null
  onClipCampaign: (campaignId: string, captions?: string) => Promise<MarketplaceClipResult>
}

const STANDING: Record<Standing, string> = {
  works: 'Worked on',
  joined: 'Joined',
  skipped: 'Skipped',
  open: 'Not joined',
  closed: 'Closed'
}
const LOGIN: Record<string, string> = {
  connected: 'Signed in',
  needs_login: 'Sign in again',
  unverified: 'Not checked',
  not_connected: 'Not signed in',
  busy: 'Busy'
}
const BEAST = 'beast_games'

/** The marketplace logins of this app. They open the marketplace's own window. */
function Logins({ market }: { market: Market }) {
  const { connections, connecting, busy, connect, check, disconnect } = market
  return (
    <div className="dk-logins">
      <ul>
        {Object.keys(SOURCE_WORDS).map((name) => {
          const c = connections.find((x) => x.marketplace === name)
          const status = c?.status ?? 'not_connected'
          const on = status === 'connected' || status === 'unverified'
          const led = status === 'connected' ? 'led-on' : status === 'needs_login' ? 'led-err' : 'led-off'
          return (
            <li key={name}>
              <span className={`led ${led}`} aria-hidden="true" />
              <p>
                <strong>{sourceName(name)}</strong>
                <small>
                  {LOGIN[status] ?? status}
                  {c?.last_checked_at && `, checked ${fmtAge(c.last_checked_at, Date.now())}`}
                </small>
              </p>
              <div className="dk-acts">
                <Btn icon="plug" onClick={() => connect(name)} disabled={connecting !== null}>
                  {connecting === name ? 'Waiting' : on ? 'Sign in again' : 'Sign in'}
                </Btn>
                {status !== 'not_connected' && (
                  <>
                    <Btn icon="check" aria-label={`Check the ${sourceName(name)} login`} onClick={() => check(name)} disabled={busy === `check:${name}`} />
                    <Btn icon="close" aria-label={`Disconnect ${sourceName(name)}`} onClick={() => disconnect(name)} disabled={busy === `off:${name}`} />
                  </>
                )}
              </div>
            </li>
          )
        })}
      </ul>
      <p className="dk-hint">You sign in in the marketplace's own window. publikclip never sees your password.</p>
    </div>
  )
}

/** CA3: one line per figure, the figure first and its platforms beside it, all in the same form. */
function Figures({ rates, words, single }: { rates: Rate[]; words: (r: Rate) => string; single: boolean }) {
  const groups = byFigure(rates, words)
  if (!groups.length) return <span className="dk-none">Unknown</span>
  return (
    <span className="dk-figures">
      {groups.map((g) => (
        <span key={g.figure}>
          <span className={g.figure === 'Unknown' ? 'dk-none' : single ? undefined : 'dk-big'}>{g.figure}</span>{' '}
          {(!single || groups.length > 1) && <small>{g.platforms.map(platformName).join(', ')}</small>}
        </span>
      ))}
    </span>
  )
}

function Row({ row, now, onOpen }: { row: CampaignRow; now: number; onOpen: () => void }) {
  return (
    <li>
      <button type="button" className={`dk-row dk-row-campaign dk-is-${row.standing}`} onClick={onOpen}>
        <span className="dk-row-main">
          <strong>{row.title}</strong>
          <span>{sourceName(row.source)}</span>
        </span>
        <span className="dk-row-num">
          <Figures rates={row.rates.filter((r) => r.usd !== null)} words={(r) => fmtRate(r.usd)} single={false} />
        </span>
        <span className="dk-row-num">
          <Figures rates={row.rates} words={(r) => needWords(r.need, r.needExact)} single />
        </span>
        <span className="dk-row-num">
          <span className={row.budgetLeft === null ? 'dk-none' : ''}>{fmtUsd(row.budgetLeft)}</span>
          {row.budgetLeft !== null && row.budgetTotal !== null && <Meter part={meter(row.budgetLeft, row.budgetTotal)} />}
        </span>
        <span className="dk-row-num">
          <span>{row.ready === null ? <span className="dk-none">Unknown</span> : fmtCount(row.ready)}</span>
          {row.posted !== null && <small>{fmtCount(row.posted)} posted</small>}
        </span>
        <span className="dk-row-state">
          <span className="dk-standing">
            <i aria-hidden="true" />
            {STANDING[row.standing]}
          </span>
          {row.why.length > 0 && <small>{row.why.join('. ')}</small>}
          {row.noPay && row.standing !== 'closed' && <small className="dk-whole">No pay expected. {row.noPay}</small>}
          {(row.expected ?? 0) > 0 && row.standing !== 'closed' && <small>We expect {fmtGuess(row.expected).replace('~', 'up to ~')} a clip</small>}
          {row.standing === 'joined' && row.lastPost && <small>Last post {fmtAge(row.lastPost, now)}</small>}
        </span>
      </button>
    </li>
  )
}

function Tokens({ list }: { list: string[] }) {
  const [copied, setCopied] = useState<string | null>(null)
  const copy = async (t: string) => {
    try {
      await navigator.clipboard.writeText(t)
      setCopied(t)
    } catch {
      setCopied(null)
    }
  }
  return (
    <div>
      <h3>Must be in the caption</h3>
      <div className="dk-acts">
        {list.map((t) => (
          <Btn key={t} icon={copied === t ? 'check' : 'copy'} onClick={() => copy(t)}>
            {t}
          </Btn>
        ))}
      </div>
      <span className="dk-hide" role="status">
        {copied && `${copied} copied`}
      </span>
    </div>
  )
}

/** What one more clip would bring, account by account. */
function OurAccounts({ list, name }: { list: OnAccount[]; name: (id: string) => string }) {
  return (
    <table className="dk-table">
      <thead>
        <tr>
          <th scope="col">On our accounts</th>
          <th scope="col">Views we usually get</th>
          <th scope="col">Views it needs</th>
          <th scope="col">Expected a clip</th>
          <th scope="col">Clips ready</th>
        </tr>
      </thead>
      <tbody>
        {list.map((a) => (
          <tr key={a.account}>
            <th scope="row">
              {name(a.account)}
              {a.blocked.length > 0 && <small>{a.blocked.join('. ')}</small>}
            </th>
            <td>
              {fmtCount(a.usual)}
              {a.settled !== null && <small>{fmtCount(a.settled)} {a.settled === 1 ? 'post' : 'posts'}</small>}
            </td>
            <td>
              {a.need === 0 && !a.needAssumed ? 'No minimum' : fmtCount(a.need)}
              {a.needAssumed && <small>a guess, its page is not read</small>}
            </td>
            <td>{a.usd === 0 ? '$0' : fmtGuess(a.usd)}</td>
            <td>
              {fmtCount(a.ready)}
              {a.byHand > 0 && <small>{fmtCount(a.byHand)} placed by hand</small>}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

function CampaignSheet({ row, now, name, market, go, onClipCampaign, onClose }: { row: CampaignRow; now: number; name: (id: string) => string; market: Market; go: Go; onClipCampaign: Props['onClipCampaign']; onClose: () => void }) {
  const [url, setUrl] = useState('')
  const { busy, error, notice } = market
  const app = row.app
  const cutId = `cut:${row.id}`
  const sendId = `send:${row.id}`
  const footage = app !== null && (app.source_footage_urls.length > 0 || app.ready_clips_count > 0)
  const tokens = app ? [...app.required_tags, ...app.required_mentions] : []

  const cut = () => market.act(cutId, 'Clipping could not start.', () => onClipCampaign(app!.id, app!.recommended_preset))
  const send = async (e: FormEvent) => {
    e.preventDefault()
    const post = url.trim()
    if (!post.startsWith('https://')) {
      market.setError('Enter the full address of the post, starting with https://')
      return
    }
    const r = await market.act(sendId, 'The post was not submitted.', async () => {
      const a = await api.marketplaceSubmitUrl(app!.id, post)
      return a.ok ? a : { ...a, message: a.marketplace_ref || a.message || `The marketplace answered: ${a.status}` }
    })
    if (!r) return
    setUrl('')
    market.setNotice(`Submitted to ${sourceName(row.source)}, ${r.status}.`)
    await Promise.all([market.readCampaigns(), market.readEarnings()])
  }

  return (
    <Sheet title={row.title} wide="wide" onClose={onClose}>
      {(close) => (
        <div className="dk-dialog-body">
          <h2>{row.title}</h2>
          <p className={`dk-standing dk-is-${row.standing}`}>
            <i aria-hidden="true" />
            {STANDING[row.standing]} at {sourceName(row.source)}
          </p>
          {error && <p className="dk-problem" role="alert">{error}</p>}
          {notice && <p className="dk-note" role="status">{notice}</p>}
          {row.why.length > 0 && (
            <div>
              <h3>{row.standing === 'skipped' ? 'Why it is skipped' : 'What holds it back'}</h3>
              <ul className="dk-list">{row.why.map((w) => <li key={w}>{w}</li>)}</ul>
            </div>
          )}

          {row.noPay && <p>No pay expected. {row.noPay}.</p>}
          {row.accounts.length > 0 && <OurAccounts list={row.accounts} name={name} />}
          <table className="dk-table">
            <thead>
              <tr>
                <th scope="col">Platform</th>
                <th scope="col">Pay per 1,000 views</th>
                <th scope="col">Views before it pays</th>
              </tr>
            </thead>
            <tbody>
              {row.rates.map((r) => (
                <tr key={r.platform}>
                  <th scope="row">{platformName(r.platform)}</th>
                  <td>
                    {fmtRate(r.usd)}
                    {app?.us_zero_platforms.includes(r.platform) && <small>Nothing for views from the US</small>}
                  </td>
                  <td>{needWords(r.need, r.needExact)}</td>
                </tr>
              ))}
            </tbody>
          </table>

          <dl className="dk-facts">
            <Fact
              name="Budget left"
              note={[
                row.budgetTotal !== null && `of ${fmtUsd(row.budgetTotal)}`,
                ageMinutes(row.budgetReadAt, now) !== null && `read ${fmtAge(row.budgetReadAt, now)}`
              ]
                .filter(Boolean)
                .join(', ')}
            >
              {fmtUsd(row.budgetLeft)}
            </Fact>
            <Fact name="Most one clip can earn">{fmtUsd(row.maxPayout)}</Fact>
            <Fact name="Ends">{row.endsAt ? fmtDay(row.endsAt) : 'Unknown'}</Fact>
            <Fact name="Our clips" note={row.posted !== null && `${fmtCount(row.posted)} posted`}>
              {row.ready === null ? 'Unknown' : `${fmtCount(row.ready)} ready`}
            </Fact>
            {app && <Fact name="Caption style">{app.recommended_preset.replace(/_/g, ' ')}</Fact>}
            {app?.requires_application && <Fact name="Before you post">Apply first</Fact>}
          </dl>

          {row.warn.length > 0 && (
            <div>
              <h3>Mind this</h3>
              <ul className="dk-list">{row.warn.map((w) => <li key={w}>{w}</li>)}</ul>
            </div>
          )}
          {row.failed.length > 0 && (
            <div>
              <h3>Checks our clips failed</h3>
              <ul className="dk-bars">
                {row.failed.map((f) => (
                  <li key={f.what}>
                    <span>{f.what}</span>
                    <Meter part={f.n / row.failed[0].n} />
                    <span>{fmtCount(f.n)}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}
          {row.codes.length > 0 && (
            <details className="dk-more-info">
              <summary>Technical details</summary>
              <p>{row.codes.join('\n')}</p>
            </details>
          )}
          {tokens.length > 0 && <Tokens list={tokens} />}
          {(row.rules || row.ruleLinks.length > 0) && (
            <details className="dk-more-info">
              <summary>Rules</summary>
              {row.rules && <p>{row.rules}</p>}
              <div className="dk-acts">
                {row.ruleLinks.map((l, i) => (
                  <Btn key={l.url} icon="open" onClick={() => openLink(l.url)}>
                    Rule page {i + 1}
                    {l.read ? '' : ', not read by the bot'}
                  </Btn>
                ))}
              </div>
            </details>
          )}
          {app && (
            <form className="dk-send" onSubmit={send}>
              <label>
                Submit a post
                <input type="url" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://" />
              </label>
              <Btn icon="send" type="submit" disabled={busy === sendId || !url.trim()}>
                {busy === sendId ? 'Sending' : 'Submit'}
              </Btn>
            </form>
          )}

          <div className="dk-dialog-actions">
            {app && (
              <Btn icon="cut" main onClick={cut} disabled={!footage || busy === cutId}>
                {busy === cutId ? 'Starting' : footage ? 'Make clips' : 'No footage to clip'}
              </Btn>
            )}
            {((row.ready ?? 0) > 0 || (row.posted ?? 0) > 0) && (
              <Btn icon="clips" onClick={() => go('clips', row.title)}>
                Its clips
              </Btn>
            )}
            {row.url && (
              <Btn icon="open" onClick={() => openLink(row.url!)}>
                Open campaign
              </Btn>
            )}
            <Btn icon="close" onClick={close}>
              Close
            </Btn>
          </div>
        </div>
      )}
    </Sheet>
  )
}

export default function Campaigns({ feed, market, go, find, onClipCampaign }: Props) {
  const { status, desk, reading, now } = feed
  const { availability, campaigns, connections, busy, error, notice, load, loaded } = market
  const rows = useMemo(() => campaignRows(status, campaigns?.campaigns ?? [], now), [status, campaigns, now])
  const [standing, setStanding] = useState<Standing | null>(null)
  const [source, setSource] = useState('')
  const [search, setSearch] = useState(find ?? '')
  const [logins, setLogins] = useState(false)
  // a clip leads to its campaign, opened, when the name is there exactly once
  const [openId, setOpenId] = useState<string | null>(() => {
    const hits = rows.filter((r) => r.title === find)
    return hits.length === 1 ? hits[0].id : null
  })

  useEffect(() => {
    load('campaigns')
  }, [load])

  const cut = useMemo(() => cutOff(status), [status])
  const addon = availability?.available === true
  // CL10: an unread list is not an empty one
  const unknown = !desk ? 'They show when the bot can be read.' : status?.campaigns ? null : 'The bot sent no list of its campaigns.'
  const waiting = rows.length === 0 && ((reading && !desk) || !availability || (addon && !loaded.campaigns))
  const q = search.trim().toLowerCase()
  const here = rows.filter((r) => {
    if (source === BEAST ? !r.app?.is_beast_games : source !== '' && r.source !== source) return false
    if (!q) return true
    const a = r.app
    return [r.title, r.id, sourceName(r.source), r.rules ?? '', ...(a ? [...a.required_tags, ...a.required_mentions] : [])].join(' ').toLowerCase().includes(q)
  })
  const list = here.filter((r) => standing === null || r.standing === standing)
  const open = rows.find((r) => r.id === openId) ?? null
  const signedIn = connections.filter((c) => c.status === 'connected' || c.status === 'unverified').length
  const sources = [...new Set(rows.map((r) => r.source))].filter(Boolean)

  const scout = async () => {
    const r = await market.act('scout', 'The marketplaces could not be read.', () => api.marketplaceScout(source && source !== BEAST ? source : undefined))
    if (!r) return
    await market.readCampaigns()
    market.setNotice(`${plural(r.scouted ?? r.campaigns?.length ?? 0, 'campaign')} read.`)
  }

  return (
    <Shell here="campaigns" go={go} feed={feed}>
      <main className="dk-main dk-main-list">
        <div className="dk-head">
          <h1>Campaigns</h1>
          {addon && (
            <div className="dk-acts">
              <Btn icon="plug" aria-expanded={logins} onClick={() => setLogins(!logins)}>
                {signedIn} of {Object.keys(SOURCE_WORDS).length} signed in
              </Btn>
              <Btn icon="refresh" main onClick={scout} disabled={busy === 'scout'}>
                {busy === 'scout' ? 'Reading' : 'Read marketplaces'}
              </Btn>
            </div>
          )}
        </div>
        {!open && error && <p className="dk-problem" role="alert">{error}</p>}
        {!open && notice && <p className="dk-note" role="status">{notice}</p>}
        {addon && logins && <Logins market={market} />}

        {waiting && <div className="dk-ghost" aria-busy="true" aria-label="Reading the campaigns" />}
        {!waiting && rows.length === 0 && (
          <div className="dk-blank">
            <h2>{unknown ? 'Campaigns are unknown' : addon ? 'No campaigns read yet' : 'Campaigns need the autoclip add-on'}</h2>
            {unknown && <p>{unknown}</p>}
            {!unknown && (addon ? <p>Sign in to a marketplace, then read the marketplaces.</p> : availability?.reason && <p>{availability.reason}</p>)}
          </div>
        )}
        {rows.length > 0 && (
          <>
            <div className="dk-tools">
              <div className="dk-chips" role="group" aria-label="Standing">
                <button type="button" aria-pressed={standing === null} onClick={() => setStanding(null)}>
                  All <span>{fmtCount(here.length)}</span>
                </button>
                {(Object.keys(STANDING) as Standing[]).map((s) => (
                  <button key={s} type="button" aria-pressed={standing === s} onClick={() => setStanding(s)}>
                    {STANDING[s]} <span>{fmtCount(here.filter((r) => r.standing === s).length)}</span>
                  </button>
                ))}
              </div>
              <label className="dk-pick dk-pick-first">
                Marketplace
                <select value={source} onChange={(e) => setSource(e.target.value)}>
                  <option value="">All</option>
                  {sources.map((s) => (
                    <option key={s} value={s}>
                      {sourceName(s)}
                    </option>
                  ))}
                  {rows.some((r) => r.app?.is_beast_games) && <option value={BEAST}>Beast Games</option>}
                </select>
              </label>
              <label className="dk-pick">
                <Icon name="research" />
                <input type="search" aria-label="Search campaigns" placeholder="Search" value={search} onChange={(e) => setSearch(e.target.value)} />
              </label>
            </div>
            {list.length === 0 ? (
              <p className="dk-clear">No campaign fits this choice</p>
            ) : (
              <div>
                <div className="dk-row-campaign dk-row-names" aria-hidden="true">
                  <span>Campaign</span>
                  <span>Pay per 1,000 views</span>
                  <span>Views before it pays</span>
                  <span>Budget left</span>
                  <span>Clips ready</span>
                  <span>Bot</span>
                </div>
                <ul className="dk-rows">
                  {list.map((r) => (
                    <Row
                      key={r.id}
                      row={r}
                      now={now}
                      onOpen={() => {
                        market.setError(null)
                        market.setNotice(null)
                        setOpenId(r.id)
                      }}
                    />
                  ))}
                </ul>
              </div>
            )}
            {cut && (
              <p className="dk-hint">
                {cut.exact
                  ? `The bot sends ${plural(cut.sent, 'campaign')}, those it worked on first. It knows ${fmtCount(cut.live)} live ${cut.live === 1 ? 'one' : 'ones'}.`
                  : `The bot sends ${fmtCount(cut.sent)} of at least ${fmtCount(cut.live)} live ${cut.live === 1 ? 'campaign' : 'campaigns'}, those it worked on first.`}
              </p>
            )}
            {availability && !addon && <p className="dk-hint">Submitting posts and making clips from here need the autoclip add-on. {availability.reason}</p>}
          </>
        )}
      </main>
      {open && <CampaignSheet key={open.id} row={open} now={now} name={(id) => accountName(id, status)} market={market} go={go} onClipCampaign={onClipCampaign} onClose={() => setOpenId(null)} />}
    </Shell>
  )
}
