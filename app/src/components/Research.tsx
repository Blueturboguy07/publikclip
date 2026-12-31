import { useEffect, useMemo, useState } from 'react'
import { api } from '../api'
import { sourceName } from '../desk/campaigns'
import { ENOUGH, byTopic, changeWords, isGone, lessons, references, viewsBy, whyEmpty } from '../desk/learn'
import type { Lesson, Reference } from '../desk/learn'
import { allPosts, fmtAge, fmtCount, fmtDay, httpsOnly, num, plural } from '../desk/model'
import { openLink } from '../desk/source'
import { Btn, Icon, Meter, platformName, Shell, Thumb } from '../desk/ui'
import type { Go } from '../desk/ui'
import type { DeskFeed } from '../desk/useDesk'
import type { Market } from '../desk/useMarket'
import type { RawChange } from '../desk/types'
import type { ResearchMoment, ResearchQueueResult, ResearchSuggestion } from '../types'

/** Research: what our results taught, videos to learn from, footage worth clipping. */

interface Props {
  feed: DeskFeed
  market: Market
  go: Go
  /** queue a suggestion; App starts the clip job when the answer says app mode */
  onQueue: (id: string) => Promise<ResearchQueueResult>
}

/** RE5 */
const UNREAD = 'Unknown: could not load results.'
const NO_LESSONS = {
  reading: 'Loading results...',
  unknown: UNREAD,
  unread: 'Unknown: the bot could not read what it learned',
  not_sent: 'Unknown (not sent yet).',
  none: 'Nothing learned yet'
}
const NO_REFERENCES = {
  reading: 'Loading videos...',
  unknown: UNREAD,
  unread: 'Unknown: the bot could not read its reference videos',
  not_sent: 'Unknown: the bot does not send its reference videos yet',
  none: 'None found yet'
}

function clock(total: number): string {
  const s = Math.max(0, Math.floor(total))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  return `${h ? `${h}:` : ''}${h ? String(m).padStart(2, '0') : m}:${String(s % 60).padStart(2, '0')}`
}

/** The page of a video, opened at a moment, where the site can do that. */
function urlAt(url: string, seconds: number): string {
  try {
    const u = new URL(url)
    const s = Math.max(0, Math.floor(seconds))
    if (/(^|\.)youtube\.com$|^youtu\.be$/.test(u.hostname)) u.searchParams.set('t', `${s}s`)
    if (/(^|\.)twitch\.tv$/.test(u.hostname)) u.searchParams.set('t', `${Math.floor(s / 3600)}h${Math.floor((s % 3600) / 60)}m${s % 60}s`)
    return u.toString()
  } catch {
    return url
  }
}

/** One bar per group. The count of posts always stands beside it. */
function LessonBars({ lesson, most = Infinity }: { lesson: Lesson; most?: number }) {
  const arms = lesson.arms.slice(0, most)
  const top = Math.max(0, ...arms.map((a) => a.value ?? 0))
  const left = lesson.arms.length - arms.length
  return (
    <div className="dk-lesson">
      <h3>{lesson.title}</h3>
      <ul className="dk-bars">
        {arms.map((a) => (
          <li key={a.name} className={a.enough ? undefined : 'dk-few'}>
            <span title={a.name}>{a.name}</span>{' '}
            {a.value === null ? <span /> : <Meter part={top ? a.value / top : 0} />}{' '}
            <span>
              {a.value === null ? 'Unknown' : fmtCount(Math.round(a.value))}{' '}
              <small>
                {plural(a.n, 'post')}
                {a.enough ? '' : ', too few'}
              </small>
            </span>
          </li>
        ))}
      </ul>
      {left > 0 && <p className="dk-hint">{fmtCount(left)} more {left === 1 ? 'campaign' : 'campaigns'} not shown</p>}
    </div>
  )
}

function Change({ c, now }: { c: RawChange; now: number }) {
  const { words, n, byPay, raw } = changeWords(c)
  const all = num(c.n_obs)
  const few = n !== null && n < ENOUGH
  const count =
    n !== null && all !== null
      ? `${fmtCount(n)} of ${plural(all, 'post')}`
      : n !== null
        ? plural(n, 'post')
        : all !== null
          ? plural(all, 'post')
          : null
  const meta = [byPay ? 'by estimated pay' : null, count, few ? 'too few' : null, fmtAge(c.ts, now)].filter(Boolean).join(', ')
  return (
    <li className={few ? 'dk-few' : undefined}>
      {words} <small>{meta}</small>
      {raw && (
        <>
          {' '}
          <details>
            <summary>Technical details</summary>{' '}
            <code>{raw}</code>
          </details>
        </>
      )}
    </li>
  )
}

const Changes = ({ list, now }: { list: RawChange[]; now: number }) => (
  <ul className="dk-list">
    {list.map((c, i) => (
      <Change key={`${c.ts}-${i}`} c={c} now={now} />
    ))}
  </ul>
)

function Ref({ r, top, busy, onUse }: { r: Reference; top: number; busy: boolean; onUse: (id: string) => void }) {
  return (
    <li className="dk-ref">
      <Thumb src={r.thumb} platform={r.platform} />
      <div className="dk-row-main">
        <strong>{r.title}</strong>{' '}
        <span>{r.channel ?? platformName(r.platform)}{r.stale && ', old'}</span>
        {r.why && (
          <>
            {' '}
            <small>{r.why}</small>
          </>
        )}
      </div>
      <dl>
        <div>
          <dt>Views</dt>
          <dd>{fmtCount(r.views)}</dd>
          {r.views !== null && <Meter part={top ? r.views / top : 0} />}
        </div>
        <div>
          <dt>Followers</dt>
          <dd>{fmtCount(r.followers)}</dd>
        </div>
        <div>
          <dt>Times its usual</dt>
          <dd>{r.perf === null ? 'Unknown' : `${r.perf.toFixed(1)}x`}</dd>
        </div>
      </dl>
      <div className="dk-acts">
        {r.own?.related_source_url && (
          <Btn icon="cut" onClick={() => onUse(r.own!.id)} disabled={busy || r.own.status === 'queued'}>
            {r.own.status === 'queued' ? 'In line' : 'Use as reference'}
          </Btn>
        )}
        <Btn icon="open" onClick={() => openLink(r.url)}>
          Watch
        </Btn>
      </div>
    </li>
  )
}

function Footage({ s, top, busy, onUse, onMove }: { s: ResearchSuggestion; top: number; busy: boolean; onUse: () => void; onMove: () => void }) {
  const queued = s.status === 'queued'
  const at = (m: ResearchMoment) => `${clock(m.start_s)} to ${clock(m.end_s)}`
  return (
    <li className="dk-ref">
      <Thumb src={httpsOnly(s.thumbnail)} platform="video" />
      <div className="dk-row-main">
        <strong>{s.title || s.url}</strong>{' '}
        <span>
          {[s.channel, s.campaign_title, sourceName(s.marketplace)].filter(Boolean).join(', ')}
          {s.stale && ', old'}
        </span>
        {s.reason && (
          <>
            {' '}
            <small>{s.reason}</small>
          </>
        )}
        {s.metrics?.requires_join === true && (
          <>
            {' '}
            <small>Join the campaign first</small>
          </>
        )}
        {s.moments.length > 0 && (
          <div className="dk-moments">
            {s.moments.map((m, i) => (
              <button key={`${m.start_s}-${i}`} type="button" title={m.note || 'Watch this moment'} onClick={() => openLink(urlAt(s.url, m.start_s))}>
                <Icon name="video" />
                {at(m)}
              </button>
            ))}
          </div>
        )}
      </div>
      <dl>
        <div>
          <dt>Score</dt>
          <dd>{s.score.toFixed(1)}</dd>
          <Meter part={top ? s.score / top : 0} />
        </div>
      </dl>
      <div className="dk-acts">
        <Btn icon="cut" onClick={onUse} disabled={busy || queued}>
          {queued ? 'In line' : 'Make clips'}
        </Btn>
        <Btn icon="open" aria-label="Watch" onClick={() => openLink(s.url)} />
        <Btn icon={queued ? 'undo' : 'close'} aria-label={queued ? 'Take out of the line' : 'Dismiss'} onClick={onMove} disabled={busy} />
      </div>
    </li>
  )
}

export default function Research({ feed, market, go, onQueue }: Props) {
  const { status, desk, phase, now } = feed
  const noAccounts = feed.errorCode === 'no_accounts'
  const { availability, connected, list, busy, error, notice, load, loaded } = market
  const [all, setAll] = useState(false)

  useEffect(() => {
    load('research')
  }, [load])

  const own = useMemo(() => (list?.suggestions ?? []).filter((s) => connected.has(s.marketplace)), [list, connected])
  const learned = useMemo(() => lessons(status), [status])
  const byCampaign = useMemo(() => viewsBy('views', 'Typical views by campaign', status ? allPosts(status) : [], (p) => p.campaign), [status])
  const refs = useMemo(() => references(status, own), [status, own])
  const footage = own.filter((s) => s.kind === 'source' && !isGone(s)).sort((a, b) => b.score - a.score)
  const topScore = Math.max(0, ...footage.map((s) => s.score))
  const topViews = Math.max(0, ...refs.map((r) => r.views ?? 0))
  const { newest, earlier } = useMemo(() => byTopic(status?.research?.changes ?? []), [status])

  const gaps = desk
    ? [
        status?.research?.changes === null ? 'The bot could not read what it changed' : null,
        status?.posts ? null : status?.recent_posts?.length ? `Views cover the ${plural(status.recent_posts.length, 'newest post', 'newest posts')}` : 'No posts were sent'
      ].filter(Boolean)
    : []

  const addon = availability?.available === true
  const running = busy === 'run'
  const slow = (list?.cooldowns ?? []).filter((c) => Date.parse(c.until) > Date.now())
  const last = list?.last_run ?? null

  const run = async () => {
    await market.act('run', 'The search failed.', () => api.researchRun())
    await market.readList()
  }
  const use = async (id: string) => {
    const r = await market.act(id, 'Could not put it in line.', () => onQueue(id))
    await market.readList()
    if (r) market.setNotice(r.mode === 'loop' ? 'In line for the bot.' : 'Clipping has started in Studio.')
  }
  const move = async (s: ResearchSuggestion) => {
    await market.act(s.id, 'That did not work.', () => (s.status === 'queued' ? api.researchRestore(s.id) : api.researchDismiss(s.id)))
    await market.readList()
  }

  return (
    <Shell here="research" go={go} feed={feed}>
      <main className="dk-main dk-main-list">
        <div className="dk-head">
          <h1>Research</h1>
          {addon && connected.size > 0 && (
            <div className="dk-acts">
              <span className="dk-hint">
                {last?.finished_at ? `Searched ${fmtAge(last.finished_at, now)}${last.status === 'ok' ? '' : `, ${last.status.replace('_', ' ')}`}` : 'Never searched'}
              </span>
              <Btn icon="refresh" main onClick={run} disabled={running}>
                {running ? 'Searching, takes minutes' : 'Search again'}
              </Btn>
            </div>
          )}
        </div>
        {error && <p className="dk-problem" role="alert">{error}</p>}
        {notice && <p className="dk-note" role="status">{notice}</p>}
        {(slow.length > 0 || last?.status === 'rate_limited') && (
          <p className="dk-note dk-note-slow" role="status">
            {slow.length > 0
              ? slow.map((c) => `${c.host.replace(/^www\./, '')}: rate-limited until ${fmtDay(c.until, now)}`).join('. ')
              : 'Rate-limited by a source'}
            . Older results shown below.
          </p>
        )}

        <section className="dk-section" aria-labelledby="dk-taught">
          <div className="dk-head">
            <h2 id="dk-taught">What our results taught</h2>
            {learned && learned.length > 0 && <span className="dk-hint">Average views of one post</span>}
          </div>
          {!learned?.length && (
            <p className="dk-clear">
              {noAccounts ? 'Connect an account to see what works on your posts.' : NO_LESSONS[whyEmpty(status, 'learned', phase)]}
            </p>
          )}
          {desk && (
            <div className="dk-lessons">
              {learned?.map((l) => <LessonBars key={l.id} lesson={l} />)}
              {byCampaign.arms.length > 0 && <LessonBars lesson={byCampaign} most={6} />}
            </div>
          )}
          {gaps.length > 0 && <p className="dk-hint">{gaps.join('. ')}.</p>}
          {newest.length > 0 && <Changes list={newest} now={now} />}
          {earlier.length > 0 && (
            <details className="dk-earlier">
              <summary>Earlier, {fmtCount(earlier.length)}</summary>
              <Changes list={earlier} now={now} />
            </details>
          )}
        </section>

        <section className="dk-section" aria-labelledby="dk-refs">
          <h2 id="dk-refs">Videos to learn from</h2>
          {refs.length === 0 ? (
            <p className="dk-clear">
              {noAccounts
                ? 'Connect an account to track reference videos.'
                : addon && !loaded.research
                  ? 'Loading videos...'
                  : NO_REFERENCES[whyEmpty(status, 'references', phase)]}
            </p>
          ) : (
            <ul className="dk-refs">
              {refs.slice(0, all ? undefined : 8).map((r) => (
                <Ref key={r.id} r={r} top={topViews} busy={busy === r.own?.id} onUse={use} />
              ))}
            </ul>
          )}
          {refs.length > 8 && !all && (
            <Btn icon="video" className="dk-more" onClick={() => setAll(true)}>
              Show all {fmtCount(refs.length)}
            </Btn>
          )}
        </section>

        <section className="dk-section" aria-labelledby="dk-footage">
          <h2 id="dk-footage">Footage to clip</h2>
          {!availability && <p className="dk-clear">Checking for footage...</p>}
          {availability && !addon && (
            <div className="dk-acts">
              <p className="dk-clear">You can make clips from your own footage in Studio.</p>
              <Btn icon="cut" onClick={() => go('studio')}>Go to Studio</Btn>
            </div>
          )}
          {addon && !loaded.research && footage.length === 0 && <p className="dk-clear">Loading footage...</p>}
          {addon && connected.size === 0 && loaded.research && (
            <div className="dk-acts">
              <p className="dk-clear">Sign in to a marketplace to find footage.</p>
              <Btn icon="plug" onClick={() => go('campaigns')}>
                Go to Campaigns
              </Btn>
            </div>
          )}
          {addon && loaded.research && connected.size > 0 && footage.length === 0 && <p className="dk-clear">{running ? 'Searching for footage...' : 'No footage found yet.'}</p>}
          {footage.length > 0 && (
            <ul className="dk-refs">
              {footage.map((s) => (
                <Footage key={s.id} s={s} top={topScore} busy={busy === s.id} onUse={() => use(s.id)} onMove={() => move(s)} />
              ))}
            </ul>
          )}
        </section>
      </main>
    </Shell>
  )
}
