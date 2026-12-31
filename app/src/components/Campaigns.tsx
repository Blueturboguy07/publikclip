import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { api, bot } from '../api'
import { PlatformMark } from '../accounts/PlatformMark'
import { ConnectEverythingButton } from '../accounts/ConnectSetup'
import { EndPastedCampaignSheet, PastedCampaignSheet } from './PastedCampaignSheet'
import { isPastedSource } from '../desk/pastedCampaign'
import { CampaignBriefPanel, OwnFootagePanel } from './CampaignDetailPanels'
import { accountName } from '../desk/accounts'
import {
  formatAccountHandle,
  MARKETPLACE_LINK_HELP,
  MARKETPLACE_LINK_STATE_LABELS,
  partitionMarketplaceAccounts
} from '../desk/marketplaceLinks'
import {
  bestOpenCampaign,
  byFigure,
  campaignRows,
  cutOff,
  expectedPerClip,
  isManualJoinSource,
  mergeProfitPlan,
  nextUp,
  profitStateLabel,
  sortCampaignRows,
  SOURCE_WORDS,
  sourceName
} from '../desk/campaigns'
import type { BestJoinCandidate, CampaignRow, CampaignSort, OnAccount, Rate, Standing } from '../desk/campaigns'
import { ageMinutes, fmtAge, fmtCount, fmtDay, fmtGuess, fmtRate, fmtUsd, meter, plural } from '../desk/model'
import { openLink } from '../desk/source'
import { Btn, Fact, Icon, Meter, needWords, platformName, Sheet, Shell } from '../desk/ui'
import type { Go } from '../desk/ui'
import type { DeskFeed } from '../desk/useDesk'
import type { Market } from '../desk/useMarket'
import { isTauriRuntime } from '../editor/bridge'
import { mockBotApp } from '../editor/mock'
import type {
  ApprovalMode,
  BotAnswer,
  BotMarketplacesAnswer,
  BotMarketplaceSetting,
  MarketplaceClipResult,
  ProfitGetAnswer,
  ProfitProfile
} from '../types'
import '../desk/ux-b.css'

/** Campaigns: ranked by expected money, with profit controls, platform guides, and quick actions. */

interface Props {
  feed: DeskFeed
  market: Market
  go: Go
  /** the campaign a clip came from */
  find: string | null
  openPlatformsSignal?: number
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
  self_reported: 'You said this is connected',
  needs_login: 'Sign in again',
  unverified: 'Not checked',
  not_connected: 'Not signed in',
  busy: 'Busy'
}
const PLATFORM_GUIDES: Record<string, string> = {
  clipster: 'Sign in, join campaigns on Clipster, then click "I joined this".',
  vyro: 'Sign in, join campaigns on Vyro, then click "I joined this".',
  clipping:
    'Sign in with Discord in your normal browser (section 4 forbids automated browsers), click "I am connected", paste campaigns via Add a campaign, and submit with the ready-to-paste link.',
  tryshoot:
    'Sign in with Google (then username and birthday), paste campaigns via Add a campaign, and submit the ready-to-paste link within 30 minutes ($10 min, 7% fee). Terms ban scraping, bypassing rate limits, and evading submission limits.',
  contentrewards: 'Brands here can refuse clips after they earn.'
}
const DEFAULT_MARKETPLACES: BotMarketplaceSetting[] = [
  { name: 'clipster', new_clips: true },
  { name: 'vyro', new_clips: true },
  {
    name: 'clipping',
    new_clips: false,
    sync_supported: false,
    sync_reason: 'Sync is off for CLIPPING because its terms (section 4) forbid automated tools. Open CLIPPING in your normal browser to check payouts.',
    bot_browser_allowed: false
  },
  {
    name: 'tryshoot',
    new_clips: false,
    sync_supported: false,
    sync_reason: 'Sync is off for Try Shoot because its terms ban scraping, bypassing rate limits, and evading submission limits. Open Try Shoot to check payouts.',
    bot_browser_allowed: true
  },
  { name: 'contentrewards', new_clips: false }
]
type CampaignRowAction = 'work' | 'skip' | 'joined'

const PROFIT_PROFILES: { value: ProfitProfile; label: string; hint: string }[] = [
  { value: 'max', label: 'Most money', hint: 'Highest expected money per clip (default)' },
  { value: 'steady', label: 'Steady', hint: 'Pays more often with steadier payouts' },
  { value: 'bold', label: 'Big hits', hint: 'Chases fewer, bigger payouts' },
  { value: 'wins', label: 'Quick wins', hint: 'Small quick payouts first, then Most money' }
]
const BEAST = 'beast_games'

/** Part 4: Clipping platforms panel with short per-platform guide and New clips switch. */
function Logins({
  market,
  marketplaces,
  marketBusy,
  onToggleNewClips,
  onChangeMode
}: {
  market: Market
  marketplaces: BotMarketplaceSetting[]
  marketBusy: Record<string, boolean>
  onToggleNewClips: (name: string, nextNewClips: boolean) => void
  onChangeMode: (event: Event, name: string, mode: ApprovalMode) => void
}) {
  const {
    connections,
    connecting,
    linking = null,
    busy,
    connect,
    linkAccount,
    confirmSelf,
    check,
    disconnect
  } = market
  const onLinkAccount = (name: string) => {
    if (linkAccount) void linkAccount(name)
    else void connect(name)
  }
  const items = marketplaces.length > 0 ? marketplaces : DEFAULT_MARKETPLACES
  const firstUnlinked = items.find((item) => {
    if (!item.new_clips) return false
    const st = connections.find((x) => x.marketplace === item.name)?.status ?? 'not_connected'
    return st !== 'connected' && st !== 'unverified'
  })?.name
  return (
    <div className="dk-logins" data-testid="platforms-panel">
      <ConnectEverythingButton />
      <ul>
        {items.map((item) => {
          const name = item.name
          const c = connections.find((x) => x.marketplace === name)
          // SITE-3: nothing here can check CLIPPING, so no row may show it as signed in or checked.
          const status = name === 'clipping' && c?.status !== 'self_reported' ? 'not_connected' : c?.status ?? 'not_connected'
          const userBrowserOnly = name === 'clipping' || item.bot_browser_allowed === false
          const selfConfirmed = status === 'self_reported'
          const on = status === 'connected' || status === 'unverified'
          const led =
            status === 'connected'
              ? 'led-on'
              : status === 'needs_login' || status === 'unverified' || status === 'self_reported'
                ? 'led-warn'
                : ''
          const saving = Boolean(marketBusy[name])
          const label = sourceName(name)
          const manualOnly = item.terms_note ? '' : item.manual_reason
          const showAccounts = on && item.new_clips && Array.isArray(item.accounts) && item.accounts.length > 0
          const { unlinked: unlinkedAccounts, linked: linkedAccounts } = showAccounts
            ? partitionMarketplaceAccounts(item.accounts)
            : { unlinked: [], linked: [] }
          const linkSupported = item.link_supported !== false
          const helpText = MARKETPLACE_LINK_HELP[name] ?? ''
          return (
            <li key={name} className={item.new_clips ? undefined : 'ux-market-off'}>
              <div className="ux-login-top">
                <div className="dk-login-head">
                  <span className={`led ${led}`} aria-hidden="true" />
                  <strong>{label}</strong>
                  <small>{LOGIN[status] ?? status}</small>
                </div>
                {PLATFORM_GUIDES[name] && <span className="ux-platform-guide">{PLATFORM_GUIDES[name]}</span>}
                {item.sync_supported === false && item.sync_reason && (
                  <span className="ux-platform-guide" data-testid={`platform-sync-reason-${name}`}>
                    {item.sync_reason}
                  </span>
                )}
                <div className="ux-market-toggle">
                  <span className="ux-market-toggle-text">New clips</span>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={item.new_clips}
                    aria-label={`New clips for ${label}`}
                    className="ux-toggle-track"
                    disabled={saving}
                    onClick={() => onToggleNewClips(name, !item.new_clips)}
                  >
                    <span className="ux-toggle-thumb" aria-hidden="true" />
                  </button>
                </div>
                <div className="review-market-mode">
                  {manualOnly ? (
                    <span className="ux-platform-guide">Ask me first · {manualOnly}</span>
                  ) : item.mode && (
                    <label>
                      <select
                        aria-label={`Posting mode for ${label}`}
                        value={item.mode ?? 'automatic'}
                        disabled={saving}
                        onChange={(event) => onChangeMode(event.nativeEvent, name, event.currentTarget.value as ApprovalMode)}
                      >
                        <option value="ask_first">Ask me first</option>
                        <option value="automatic">Automatic</option>
                      </select>
                    </label>
                  )}
                  {item.terms_note && <span className="ux-platform-guide">{item.terms_note}</span>}
                </div>
                {showAccounts && (
                  <div className="ux-link-block" data-testid={`platform-links-${name}`}>
                    {unlinkedAccounts.length > 0 && (
                      <ul className="ux-link-list">
                        {unlinkedAccounts.map((acct, idx) => (
                          <li
                            key={`${acct.id}-${acct.platform}`}
                            className="ux-link-row"
                            data-testid={`platform-link-row-${name}-${acct.id}`}
                          >
                            <div className="ux-link-main">
                              <span className="ux-link-id">
                                <PlatformMark platform={acct.platform} size={14} />
                                <span className="ux-link-handle">{formatAccountHandle(acct.handle)}</span>
                              </span>
                              <span className={`ux-link-state ux-link-state-${acct.state}`}>
                                {MARKETPLACE_LINK_STATE_LABELS[acct.state]}
                              </span>
                              {linkSupported && (
                                <button
                                  type="button"
                                  className="dk-btn ux-acct-link-btn"
                                  title={`Link ${formatAccountHandle(acct.handle)} on ${label}`}
                                  onClick={() => onLinkAccount(name)}
                                  disabled={linking === name || connecting === name || busy === `check:${name}`}
                                >
                                  {linking === name ? 'Linking...' : 'Link'}
                                </button>
                              )}
                            </div>
                            {idx === 0 && helpText && (
                              <p className="ux-link-help" data-testid={`platform-link-help-${name}`}>
                                {helpText}
                              </p>
                            )}
                          </li>
                        ))}
                      </ul>
                    )}
                    {linkedAccounts.length > 0 && (
                      <p className="ux-link-collapsed" data-testid={`platform-linked-summary-${name}`}>
                        {linkedAccounts.length} linked
                      </p>
                    )}
                  </div>
                )}
              </div>
              <div className="dk-acts">
                {userBrowserOnly ? (
                  <>
                    <Btn icon="open" onClick={() => openLink('https://clipping.net/c/discover')}>
                      Open {label}
                    </Btn>
                    {!selfConfirmed ? (
                      <Btn
                        icon="check"
                        onClick={() => void confirmSelf?.(name, true)}
                        disabled={busy === `self:${name}`}
                      >
                        I am connected
                      </Btn>
                    ) : (
                      <Btn
                        icon="close"
                        aria-label={`Clear ${label} connection`}
                        onClick={() => void confirmSelf?.(name, false)}
                        disabled={busy === `self:${name}`}
                      >
                        Not connected
                      </Btn>
                    )}
                  </>
                ) : (
                  <>
                    <Btn
                      icon="plug"
                      main={item.new_clips && !on && name === firstUnlinked}
                      onClick={() => connect(name)}
                      disabled={connecting === name || linking === name}
                    >
                      {connecting === name ? 'Opening' : on ? 'Sign in again' : 'Sign in'}
                    </Btn>
                    {on && (
                      <>
                        <Btn icon="check" onClick={() => check(name)} disabled={busy === `check:${name}` || linking === name}>
                          Check
                        </Btn>
                        <Btn icon="close" aria-label={`Disconnect ${label}`} onClick={() => disconnect(name)} disabled={busy === `off:${name}` || linking === name} />
                      </>
                    )}
                  </>
                )}
              </div>
            </li>
          )
        })}
      </ul>
      <p className="dk-hint">Sign in directly on the site. We never see your password.</p>
    </div>
  )
}

/** Part 3: Four profit profiles in one bar + profit ranking on/off switch. */
function ProfitBar({
  profile,
  enabled,
  busy,
  onChange
}: {
  profile: ProfitProfile
  enabled: boolean
  busy: boolean
  onChange: (nextProfile: ProfitProfile, nextEnabled: boolean) => void
}) {
  return (
    <section className="ux-profit-bar" aria-label="Profit strategy">
      <div className="ux-profit-modes">
        <span className="ux-profit-label">Strategy</span>
        <div className="dk-seg" role="group" aria-label="Profit profile">
          {PROFIT_PROFILES.map((m) => (
            <button
              key={m.value}
              type="button"
              title={m.hint}
              aria-pressed={profile === m.value}
              disabled={busy}
              onClick={() => onChange(m.value, enabled)}
            >
              {m.label}
            </button>
          ))}
        </div>
      </div>
      <label className="ux-switch">
        <input
          type="checkbox"
          checked={enabled}
          disabled={busy}
          onChange={(e) => onChange(profile, e.target.checked)}
        />
        <span>Profit ranking</span>
      </label>
    </section>
  )
}

/** Part 3: Best open campaign to join on top. */
function BestJoinCard({
  candidate,
  busyKey,
  onOpenRow,
  onAct
}: {
  candidate: BestJoinCandidate
  busyKey: string | null
  onOpenRow: (id: string) => void
  onAct: (id: string, action: CampaignRowAction, title: string) => void
}) {
  const pasted = isPastedSource(candidate.source)
  const manualJoin = pasted || isManualJoinSource(candidate.source)
  const joinBusy = busyKey === `joined:${candidate.id}`
  return (
    <section className="ux-best-join" aria-label="Best open campaign to join">
      <div className="ux-best-join-copy">
        <span className="ux-best-join-kicker">Best open campaign to join</span>
        <strong>{candidate.title}</strong>
        <div className="ux-best-join-meta">
          <span>{sourceName(candidate.source)}</span>
          {candidate.usdPerClip !== null && candidate.usdPerClip > 0 && (
            <span>Est. {fmtGuess(candidate.usdPerClip)}/clip</span>
          )}
          <span>{candidate.reason}</span>
        </div>
      </div>
      <div className="ux-best-join-acts">
        {candidate.url && (
          <Btn icon="open" main={!manualJoin} onClick={() => openLink(candidate.url!)}>
            Open campaign
          </Btn>
        )}
        {manualJoin && (
          <Btn
            icon="check"
            main
            disabled={joinBusy}
            onClick={() => onAct(candidate.id, 'joined', candidate.title)}
          >
            {joinBusy ? 'Saving...' : pasted ? 'I joined' : 'I joined this'}
          </Btn>
        )}
        {candidate.rowId && (
          <Btn icon="target" onClick={() => onOpenRow(candidate.rowId!)}>
            Details
          </Btn>
        )}
      </div>
    </section>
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

function Row({
  row,
  now,
  busyKey,
  marketBusy,
  onOpen,
  onEnd,
  onAct,
  onTurnOnMarketplace
}: {
  row: CampaignRow
  now: number
  busyKey: string | null
  marketBusy: Record<string, boolean>
  onOpen: () => void
  onEnd: () => void
  onAct: (id: string, action: CampaignRowAction, title: string) => void
  onTurnOnMarketplace: (name: string) => void
}) {
  const exp = expectedPerClip(row)
  const pasted = isPastedSource(row.source)
  const manualJoin = pasted ? row.joined === false : row.standing === 'open' && isManualJoinSource(row.source)
  const blockedWhy = row.why.length > 0 ? row.why.join('. ') : null
  const oneLineWhy =
    row.unfairRules || row.marketplaceOff !== null || row.standing === 'skipped'
      ? blockedWhy || row.worth?.reason || (row.noPay ? `No pay expected: ${row.noPay}` : null)
      : row.worth?.reason ||
        blockedWhy ||
        (row.noPay && row.standing !== 'closed' ? `No pay expected: ${row.noPay}` : null)

  return (
    <li className="ux-row-item">
      <button type="button" className={`dk-row dk-row-campaign dk-is-${row.standing}`} onClick={onOpen}>
        <span className="dk-row-main">
          <strong>{row.title}</strong>
          <span>{sourceName(row.source)}</span>
          {oneLineWhy && <small>{oneLineWhy}</small>}
        </span>
        <span className="dk-row-num">
          {exp !== null && row.standing !== 'closed' ? (
            <>
              <span className="ux-worth-money">{exp === 0 ? '$0/clip' : `${fmtGuess(exp)}/clip`}</span>
              <Figures rates={row.rates.filter((r) => r.usd !== null)} words={(r) => fmtRate(r.usd)} single />
            </>
          ) : (
            <Figures rates={row.rates.filter((r) => r.usd !== null)} words={(r) => fmtRate(r.usd)} single={false} />
          )}
        </span>
        <span className="dk-row-num">
          <Figures rates={row.rates} words={(r) => needWords(r.need, r.needExact)} single />
        </span>
        <span className="dk-row-num">
          <span className={row.budgetLeft === null ? 'dk-none' : ''}>{fmtUsd(row.budgetLeft)}</span>
          {row.budgetLeft !== null && row.budgetTotal !== null && <Meter part={meter(row.budgetLeft, row.budgetTotal)} />}
        </span>
        <span className="dk-row-num">
          <span className={row.ready === null ? 'dk-none' : ''}>{fmtCount(row.ready)}</span>
          {row.posted !== null && row.posted > 0 && <small>{fmtCount(row.posted)} posted</small>}
        </span>
        <span className="dk-row-state">
          {row.worth && row.standing !== 'skipped' ? (
            <span className={`ux-worth-pill ux-worth-${row.worth.state}`}>{profitStateLabel(row.worth)}</span>
          ) : (
            <span className="dk-standing">
              <i aria-hidden="true" />
              {STANDING[row.standing]}
            </span>
          )}
          {row.worth && row.standing !== 'skipped' && <small>{STANDING[row.standing]}</small>}
          {row.standing === 'joined' && row.lastPost && <small>Last post {fmtAge(row.lastPost, now)}</small>}
        </span>
      </button>

      {row.standing !== 'closed' && (
        <div className="ux-row-acts" role="group" aria-label={`Actions for ${row.title}`}>
          {pasted && row.url && (
            <button type="button" className="ux-mini-btn" onClick={() => openLink(row.url!)}><Icon name="open" />Open campaign</button>
          )}
          {manualJoin && (
            <button
              type="button"
              className="ux-mini-btn ux-mini-btn-main"
              disabled={busyKey === `joined:${row.id}`}
              onClick={() => onAct(row.id, 'joined', row.title)}
            >
              <Icon name="check" />{busyKey === `joined:${row.id}` ? 'Saving...' : pasted ? 'I joined' : 'I joined this'}
            </button>
          )}
          {pasted && <button type="button" className="ux-mini-btn" onClick={onEnd}><Icon name="stop" />End</button>}
          {(!pasted || row.unfairRules) && (row.standing === 'skipped' ? (
            row.marketplaceOff ? (
              <button
                type="button"
                className="ux-mini-btn"
                disabled={Boolean(marketBusy[row.marketplaceOff])}
                onClick={() => onTurnOnMarketplace(row.marketplaceOff!)}
              >
                {marketBusy[row.marketplaceOff] ? 'Turning on...' : `Turn on ${sourceName(row.marketplaceOff)}`}
              </button>
            ) : (
              <button
                type="button"
                className={row.unfairRules ? 'ux-mini-btn' : 'ux-mini-btn ux-mini-btn-main'}
                disabled={busyKey === `work:${row.id}`}
                onClick={() => onAct(row.id, 'work', row.title)}
              >
                <Icon name="play" />{row.unfairRules ? 'Work anyway' : 'Work on'}
              </button>
            )
          ) : (
            <button
              type="button"
              className="ux-mini-btn"
              disabled={busyKey === `skip:${row.id}`}
              onClick={() => onAct(row.id, 'skip', row.title)}
            >
              <Icon name="close" />
              Skip
            </button>
          ))}
        </div>
      )}
    </li>
  )
}

/** CA15: the three campaigns the bot makes the next clips for, and why. */
function NextUp({ rows, onOpen }: { rows: CampaignRow[]; onOpen: (id: string) => void }) {
  if (rows.length === 0) return null
  return (
    <section className="dk-next" aria-labelledby="dk-next-h">
      <h2 id="dk-next-h">Next clips go to</h2>
      <ol>
        {rows.map((r) => (
          <li key={r.id}>
            <button type="button" onClick={() => onOpen(r.id)}>
              <strong>{r.title}</strong>
              <span>{r.worth!.reason}</span>
            </button>
          </li>
        ))}
      </ol>
    </section>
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
              {a.needAssumed && <small>Guess (page unread)</small>}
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

function CampaignSheet({
  row,
  now,
  name,
  market,
  marketError,
  marketBusy,
  go,
  busyKey,
  onAct,
  onTurnOnMarketplace,
  remoteOnly,
  savedOwnSources,
  onSaveOwnSources,
  onRefreshDesk,
  onClipCampaign,
  onClose
}: {
  row: CampaignRow
  now: number
  name: (id: string) => string
  market: Market
  marketError: string | null
  marketBusy: Record<string, boolean>
  go: Go
  busyKey: string | null
  onAct: (id: string, action: CampaignRowAction, title: string) => void
  onTurnOnMarketplace: (name: string) => void
  remoteOnly: boolean
  savedOwnSources?: string[]
  onSaveOwnSources: (campaignId: string, links: string[]) => void
  onRefreshDesk: () => void
  onClipCampaign: Props['onClipCampaign']
  onClose: () => void
}) {
  const [url, setUrl] = useState('')
  const { busy, error, notice } = market
  const sheetError = error || marketError
  const pasted = isPastedSource(row.source)
  const app = pasted ? null : row.app
  const cutId = `cut:${row.id}`
  const sendId = `send:${row.id}`
  const footage = app !== null && (app.source_footage_urls.length > 0 || app.ready_clips_count > 0)
  const tokens = app ? [...app.required_tags, ...app.required_mentions] : []
  const manualJoin = pasted ? row.joined === false : row.standing === 'open' && isManualJoinSource(row.source)

  const cut = () => market.act(cutId, 'Clipping could not start.', () => onClipCampaign(app!.id, app!.recommended_preset))
  const send = async (e: FormEvent) => {
    e.preventDefault()
    const post = url.trim()
    if (!post.startsWith('https://')) {
      market.setError('Enter full URL starting with https://')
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
            {row.worth && row.standing !== 'skipped' && (
              <>
                {' '}
                <span className={`ux-worth-pill ux-worth-${row.worth.state}`}>{profitStateLabel(row.worth)}</span>
              </>
            )}
          </p>
          {sheetError && <p className="dk-problem" role="alert">{sheetError}</p>}
          {notice && <p className="dk-note" role="status">{notice}</p>}
          {row.why.length > 0 && (
            <div>
              <h3>{row.standing === 'skipped' ? 'Why it is skipped' : 'What holds it back'}</h3>
              <ul className="dk-list">{row.why.map((w) => <li key={w}>{w}</li>)}</ul>
            </div>
          )}

          {row.worth && (
            <p>
              Est. {fmtGuess(row.worth.usd)}/clip.
              {row.worth.reason ? ` ${/[.!?]$/.test(row.worth.reason.trim()) ? row.worth.reason.trim() : `${row.worth.reason.trim()}.`}` : ''}
              {row.worth.paid !== null && ` About ${row.worth.paid}% of clips get paid.`}
            </p>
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
                    {app?.us_zero_platforms.includes(r.platform) && <small>Nothing for US views</small>}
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

          {row.source.toLowerCase() === 'clipster' && (
            <CampaignBriefPanel
              campaignId={row.botId}
              fallbackBrief={row.checklistBrief}
              remoteOnly={remoteOnly}
              onChanged={onRefreshDesk}
            />
          )}

          <OwnFootagePanel
            campaignId={row.botId}
            initialLinks={row.userSources}
            savedLinks={savedOwnSources}
            remoteOnly={remoteOnly}
            onSaveLinks={onSaveOwnSources}
            onChanged={onRefreshDesk}
          />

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
                    {l.read ? '' : ' (unread)'}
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
            {manualJoin && row.standing !== 'closed' && (
              <Btn
                icon="check"
                main
                disabled={busyKey === `joined:${row.id}`}
                onClick={() => onAct(row.id, 'joined', row.title)}
              >
                <Icon name="check" />{busyKey === `joined:${row.id}` ? 'Saving...' : pasted ? 'I joined' : 'I joined this'}
              </Btn>
            )}
            {row.standing !== 'closed' &&
              (row.standing === 'skipped' ? (
                row.marketplaceOff ? (
                  <Btn
                    icon="check"
                    disabled={Boolean(marketBusy[row.marketplaceOff])}
                    onClick={() => onTurnOnMarketplace(row.marketplaceOff!)}
                  >
                    {marketBusy[row.marketplaceOff] ? 'Turning on...' : `Turn on ${sourceName(row.marketplaceOff)}`}
                  </Btn>
                ) : (
                  <Btn
                    icon="check"
                    main={!manualJoin && !row.unfairRules}
                    disabled={busyKey === `work:${row.id}`}
                    onClick={() => onAct(row.id, 'work', row.title)}
                  >
                    <Icon name="play" />{row.unfairRules ? 'Work anyway' : 'Work on'}
                  </Btn>
                )
              ) : (
                <Btn
                  icon="close"
                  disabled={busyKey === `skip:${row.id}`}
                  onClick={() => onAct(row.id, 'skip', row.title)}
                >
                  Skip
                </Btn>
              ))}
            {app && (
              <Btn icon="cut" main={!manualJoin} onClick={cut} disabled={!footage || busy === cutId}>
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

const PLATFORMS_CLOSED = 'campaigns.platformsClosed'

/** The user closed the platforms panel: it stays closed when they come back to this screen (UX54). */
function platformsClosed(): boolean {
  try {
    return sessionStorage.getItem(PLATFORMS_CLOSED) === '1'
  } catch {
    return false
  }
}

function rememberPlatformsClosed(closed: boolean) {
  try {
    if (closed) sessionStorage.setItem(PLATFORMS_CLOSED, '1')
    else sessionStorage.removeItem(PLATFORMS_CLOSED)
  } catch {
    // Without storage the panel opens again next time.
  }
}

export default function Campaigns({ feed, market, go, find, openPlatformsSignal, onClipCampaign }: Props) {
  const { status, desk, reading, now } = feed
  const refreshAfterChange = feed.readAfterChange ?? feed.read
  const { availability, campaigns, connections, busy, error, notice, load, loaded } = market
  const [profitPlan, setProfitPlan] = useState<ProfitGetAnswer | null>(null)
  const [profitProfile, setProfitProfile] = useState<ProfitProfile>('max')
  const [profitEnabled, setProfitEnabled] = useState(true)
  const [profitBusy, setProfitBusy] = useState(false)
  const [marketplaces, setMarketplaces] = useState<BotMarketplaceSetting[]>(DEFAULT_MARKETPLACES)
  const [marketBusy, setMarketBusy] = useState<Record<string, boolean>>({})
  const [marketError, setMarketError] = useState<string | null>(null)
  const [actBusy, setActBusy] = useState<string | null>(null)
  const [actBanner, setActBanner] = useState<{ ok: boolean; text: string } | null>(null)
  const [adding, setAdding] = useState(false)
  const [ending, setEnding] = useState<CampaignRow | null>(null)
  const [sortBy, setSortBy] = useState<CampaignSort>('expected')
  const [ownSourcesByCampaign, setOwnSourcesByCampaign] = useState<Record<string, string[]>>({})
  const remoteOnly = feed.source === 'published'
  const handleSaveOwnSources = useCallback((campaignId: string, links: string[]) => {
    setOwnSourcesByCampaign((cur) => ({ ...cur, [campaignId]: links }))
  }, [])

  const baseRows = useMemo(() => campaignRows(status, campaigns?.campaigns ?? [], now), [status, campaigns, now])
  const rows = useMemo(() => mergeProfitPlan(baseRows, profitPlan), [baseRows, profitPlan])

  const [standing, setStanding] = useState<Standing | null>(null)
  const [source, setSource] = useState('')
  const [search, setSearch] = useState(find ?? '')
  const [logins, setLogins] = useState(false)
  const userToggledLogins = useRef(false)
  // Sign-ins at the last switch flip: the panel stays as it is while only the switches change (UX54).
  const signedInAtFlip = useRef<number | null>(null)

  // a clip leads to its campaign, opened, when the name is there exactly once
  const [openId, setOpenId] = useState<string | null>(() => {
    const hits = rows.filter((r) => r.title === find)
    return hits.length === 1 ? hits[0].id : null
  })

  const loadProfit = useCallback(async () => {
    if (!isTauriRuntime()) return
    try {
      const res = await bot.profitGet()
      if (res.ok) {
        setProfitPlan(res)
        if (PROFIT_PROFILES.some((m) => m.value === res.profile)) {
          setProfitProfile(res.profile)
        }
        setProfitEnabled(Boolean(res.enabled))
      }
    } catch {
      // Bot bridge may still be starting up.
    }
  }, [])

  const loadMarketplaces = useCallback(async () => {
    try {
      const res = isTauriRuntime()
        ? await bot.marketplacesGet()
        : ((await mockBotApp('marketplaces-get', [])) as BotAnswer<BotMarketplacesAnswer>)
      if (res.ok && Array.isArray(res.marketplaces) && res.marketplaces.length > 0) {
        setMarketplaces(res.marketplaces)
      }
    } catch {
      // Bot bridge may still be starting up.
    }
  }, [])

  useEffect(() => {
    load('campaigns')
    void loadProfit()
    void loadMarketplaces()
  }, [load, loadProfit, loadMarketplaces])
  useEffect(() => {
    if (market.scans > 0) {
      void loadProfit()
      void loadMarketplaces()
    }
  }, [market.scans, loadProfit, loadMarketplaces])
  useEffect(() => {
    if ((market.linkChecks ?? 0) > 0) {
      void loadMarketplaces()
    }
  }, [market.linkChecks, loadMarketplaces])
  useEffect(() => {
    if (openPlatformsSignal && openPlatformsSignal > 0) {
      userToggledLogins.current = true
      setLogins(true)
    }
  }, [openPlatformsSignal])

  const offMarketplaces = useMemo(
    () => new Set(marketplaces.filter((m) => !m.new_clips).map((m) => m.name.toLowerCase())),
    [marketplaces]
  )
  const enabledMarketplaces = useMemo(
    () => marketplaces.filter((m) => m.new_clips),
    [marketplaces]
  )
  const enabledNames = useMemo(
    () => new Set(enabledMarketplaces.map((m) => m.name)),
    [enabledMarketplaces]
  )
  const cut = useMemo(() => cutOff(status), [status])
  const addon = availability?.available === true
  const signedIn = connections.filter(
    (c) => enabledNames.has(c.marketplace) && (c.status === 'connected' || c.status === 'unverified')
  ).length
  const signedInAny = connections.filter((c) => c.status === 'connected' || c.status === 'unverified').length
  const totalPlatforms = enabledMarketplaces.length

  // UX54: count and auto-open only over marketplaces that are on.
  useEffect(() => {
    if (signedInAtFlip.current === signedInAny) return
    signedInAtFlip.current = null
    if (addon && !userToggledLogins.current) {
      setLogins(totalPlatforms > 0 && signedIn === 0 && !platformsClosed())
    }
  }, [addon, signedIn, signedInAny, totalPlatforms])

  const toggleLogins = () => {
    userToggledLogins.current = true
    rememberPlatformsClosed(logins)
    setLogins(!logins)
  }

  const handleProfitChange = async (nextProfile: ProfitProfile, nextEnabled: boolean) => {
    const prevProfile = profitProfile
    const prevEnabled = profitEnabled
    setProfitProfile(nextProfile)
    setProfitEnabled(nextEnabled)
    setActBanner(null)
    if (!isTauriRuntime()) return
    setProfitBusy(true)
    try {
      const res = await bot.profitSet({ profile: nextProfile, enabled: nextEnabled })
      if (!res.ok) {
        setProfitProfile(prevProfile)
        setProfitEnabled(prevEnabled)
        setActBanner({ ok: false, text: res.error || 'Could not update profit strategy.' })
      } else {
        setProfitProfile(res.profile)
        setProfitEnabled(Boolean(res.enabled))
        const label = PROFIT_PROFILES.find((m) => m.value === res.profile)?.label ?? res.profile
        setActBanner({
          ok: true,
          text: res.enabled ? `Strategy set to ${label}.` : `Profit ranking turned off (saved ${label}).`
        })
        await loadProfit()
        refreshAfterChange()
      }
    } catch {
      setProfitProfile(prevProfile)
      setProfitEnabled(prevEnabled)
      setActBanner({ ok: false, text: 'Could not reach the posting bot.' })
    } finally {
      setProfitBusy(false)
    }
  }

  const handleMarketplaceToggle = async (name: string, nextNewClips: boolean) => {
    const key = name.toLowerCase()
    const prevValue = marketplaces.find((m) => m.name === key)?.new_clips ?? !nextNewClips
    setMarketplaces((cur) => cur.map((m) => (m.name === key ? { ...m, new_clips: nextNewClips } : m)))
    setMarketBusy((cur) => ({ ...cur, [key]: true }))
    signedInAtFlip.current = signedInAny
    setMarketError(null)
    market.setError(null)
    try {
      const res = isTauriRuntime()
        ? await bot.marketplacesSet({ name: key, new_clips: nextNewClips })
        : ((await mockBotApp('marketplaces-set', ['--name', key, '--new-clips', String(nextNewClips)])) as BotAnswer<BotMarketplacesAnswer>)
      if (!res.ok) {
        setMarketplaces((cur) => cur.map((m) => (m.name === key ? { ...m, new_clips: prevValue } : m)))
        const msg = res.error || `Could not update ${sourceName(key)}.`
        setMarketError(msg)
        market.setError(msg)
      } else {
        // Take only the flipped row: with two flips under way, an older reply still holds the other row's old value.
        const saved = Array.isArray(res.marketplaces) ? res.marketplaces.find((m) => m.name === key) : undefined
        if (saved) setMarketplaces((cur) => cur.map((m) => (m.name === key ? saved : m)))
        if (isTauriRuntime()) {
          await loadProfit()
          feed.read()
        }
      }
    } catch {
      setMarketplaces((cur) => cur.map((m) => (m.name === key ? { ...m, new_clips: prevValue } : m)))
      const msg = 'Could not reach the posting bot.'
      setMarketError(msg)
      market.setError(msg)
    } finally {
      setMarketBusy((cur) => {
        const copy = { ...cur }
        delete copy[key]
        return copy
      })
    }
  }

  const handleMarketplaceMode = async (event: Event, name: string, mode: ApprovalMode) => {
    setMarketBusy((cur) => ({ ...cur, [name]: true }))
    setMarketError(null)
    try {
      if (!isTauriRuntime()) {
        setMarketplaces((cur) => cur.map((row) => row.name === name ? { ...row, mode } : row))
        return
      }
      const result = await bot.reviewMode(event, name, mode)
      if (!result.ok) {
        setMarketError(result.error)
        return
      }
      const saved = result.marketplaces.find((row) => row.name === name)
      if (saved) setMarketplaces((cur) => cur.map((row) => row.name === name ? saved : row))
    } catch {
      setMarketError('Could not reach the posting bot.')
    } finally {
      setMarketBusy((cur) => ({ ...cur, [name]: false }))
    }
  }

  const handleTurnOnMarketplace = (name: string) => {
    void handleMarketplaceToggle(name, true)
  }

  const handleCampaignAct = async (id: string, action: CampaignRowAction, title: string) => {
    const key = `${action}:${id}`
    setActBusy(key)
    setActBanner(null)
    try {
      if (!isTauriRuntime()) {
        setActBanner({ ok: false, text: 'Bot actions require the desktop app.' })
        return
      }
      const res =
        action === 'joined'
          ? await bot.campaignJoined(id)
          : await bot.setCampaign(id, action)
      if (!res.ok) {
        setActBanner({ ok: false, text: res.error || `Could not update ${title}.` })
      } else {
        const verb =
          action === 'skip'
            ? 'Skipped'
            : action === 'work'
              ? 'Working on'
              : 'Marked joined:'
        setActBanner({ ok: true, text: `${verb} ${title}.` })
        await loadProfit()
        refreshAfterChange()
      }
    } catch {
      setActBanner({ ok: false, text: 'Could not reach the posting bot.' })
    } finally {
      setActBusy(null)
    }
  }

  // CL10: an unread list is not an empty one
  const unknown = !status?.campaigns && feed.errorCode !== 'no_accounts'
  const waiting = rows.length === 0 && ((reading && !desk) || !availability || (addon && !loaded.campaigns))
  const q = search.trim().toLowerCase()
  const here = rows.filter((r) => {
    if (source === BEAST ? !r.app?.is_beast_games : source !== '' && r.source !== source) return false
    if (!q) return true
    const a = r.app
    return [r.title, r.id, sourceName(r.source), r.rules ?? '', ...(a ? [...a.required_tags, ...a.required_mentions] : [])].join(' ').toLowerCase().includes(q)
  })
  const next = useMemo(() => nextUp(rows, 3, offMarketplaces), [rows, offMarketplaces])
  const bestJoin = useMemo(() => bestOpenCampaign(rows, profitPlan, offMarketplaces), [rows, profitPlan, offMarketplaces])
  const list = useMemo(
    () => sortCampaignRows(here.filter((r) => standing === null || r.standing === standing), sortBy),
    [here, standing, sortBy]
  )
  const open = rows.find((r) => r.id === openId) ?? null
  const sourceOrder = Object.keys(SOURCE_WORDS)
  const sources = [...new Set(rows.map((r) => r.source))]
    .filter(Boolean)
    .sort((a, b) => {
      const ai = sourceOrder.indexOf(a)
      const bi = sourceOrder.indexOf(b)
      if (ai !== -1 || bi !== -1) return (ai === -1 ? 999 : ai) - (bi === -1 ? 999 : bi)
      return a.localeCompare(b)
    })

  const show = (id: string) => {
    setMarketError(null)
    market.setError(null)
    market.setNotice(null)
    setOpenId(id)
  }

  const scout = async () => {
    if (signedInAny === 0) {
      userToggledLogins.current = true
      setLogins(true)
      return
    }
    const r = await market.act('scout', 'Could not refresh campaigns.', () => api.marketplaceScout(source && source !== BEAST ? source : undefined))
    if (!r) return
    await Promise.all([market.readCampaigns(), loadProfit()])
    market.setNotice(`${plural(r.scouted ?? r.campaigns?.length ?? 0, 'campaign')} refreshed.`)
  }

  return (
    <Shell here="campaigns" go={go} feed={feed}>
      <main className="dk-main dk-main-list">
        <div className="dk-head">
          <h1>Campaigns</h1>
          <div className="dk-acts">
            <Btn icon="edit" main onClick={() => setAdding(true)}>Add a campaign</Btn>
            {addon && <>
              <Btn icon="plug" aria-expanded={logins} onClick={toggleLogins}>
                Platforms {signedIn}/{totalPlatforms}
              </Btn>
              <Btn icon="refresh" main={signedIn > 0 && feed.errorCode !== 'no_accounts'} onClick={scout} disabled={busy === 'scout'}>
                {busy === 'scout' ? 'Refreshing...' : 'Refresh campaigns'}
              </Btn>
            </>}
          </div>
        </div>
        {!open && (error || marketError) && <p className="dk-problem" role="alert">{error || marketError}</p>}
        {!open && notice && <p className="dk-note" role="status">{notice}</p>}
        {actBanner && (
          <p className={actBanner.ok ? 'dk-note' : 'dk-problem'} role={actBanner.ok ? 'status' : 'alert'}>
            {actBanner.text}
          </p>
        )}
        {addon && logins && (
          <Logins
            market={market}
            marketplaces={marketplaces}
            marketBusy={marketBusy}
            onToggleNewClips={handleMarketplaceToggle}
            onChangeMode={handleMarketplaceMode}
          />
        )}
        {!waiting && (addon || rows.length > 0) && (
          <ProfitBar profile={profitProfile} enabled={profitEnabled} busy={profitBusy} onChange={handleProfitChange} />
        )}

        {waiting && <div className="dk-ghost" aria-busy="true" aria-label="Reading campaigns" />}
        {!waiting && rows.length === 0 && (
          <div className="dk-blank">
            <h2>{busy === 'scout' ? 'Loading campaigns...' : unknown ? 'Campaign list unavailable' : addon ? 'No campaigns read yet' : 'No campaigns to show'}</h2>
            <p>
              {busy === 'scout'
                ? 'This can take a minute.'
                : unknown
                ? !desk
                  ? 'Campaign list could not be loaded.'
                  : 'Bot did not send a campaign list.'
                : addon
                  ? signedIn
                    ? 'Click Refresh campaigns to load active offers.'
                    : 'Sign in to a clipping platform above to see campaigns.'
                  : 'Open Studio to make clips from your own videos.'}
            </p>
            {!unknown && addon && totalPlatforms > 0 && signedIn === 0 && !logins && (
              <Btn icon="plug" main={feed.errorCode !== 'no_accounts'} onClick={toggleLogins}>
                Platforms {signedIn}/{totalPlatforms}
              </Btn>
            )}
            {!unknown && !addon && <Btn icon="cut" onClick={() => go('studio')}>Go to Studio</Btn>}
          </div>
        )}
        {rows.length > 0 && (
          <>
            {bestJoin && (
              <BestJoinCard
                candidate={bestJoin}
                busyKey={actBusy}
                onOpenRow={show}
                onAct={handleCampaignAct}
              />
            )}
            <NextUp rows={next} onOpen={show} />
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
                Sort
                <select value={sortBy} onChange={(e) => setSortBy(e.target.value as CampaignSort)}>
                  <option value="expected">Expected money</option>
                  <option value="standing">Standing</option>
                  <option value="rate">Pay rate</option>
                  <option value="budget">Budget left</option>
                </select>
              </label>
              <label className="dk-pick">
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
              <p className="dk-clear">No campaign matches this filter</p>
            ) : (
              <div>
                <div className="dk-row-campaign dk-row-names" aria-hidden="true">
                  <span>Campaign</span>
                  <span>Expected / rate</span>
                  <span>Views needed</span>
                  <span>Budget left</span>
                  <span>Clips ready</span>
                  <span>State</span>
                </div>
                <ul className="dk-rows">
                  {list.map((r) => (
                    <Row
                      key={r.id}
                      row={r}
                      now={now}
                      busyKey={actBusy}
                      marketBusy={marketBusy}
                      onOpen={() => show(r.id)}
                      onEnd={() => setEnding(r)}
                      onAct={handleCampaignAct}
                      onTurnOnMarketplace={handleTurnOnMarketplace}
                    />
                  ))}
                </ul>
              </div>
            )}
            {cut && (
              <p className="dk-hint">
                Showing {fmtCount(cut.sent)} of {cut.exact ? '' : 'at least '}{fmtCount(cut.live)} live campaigns (active first).
              </p>
            )}
            {availability && !addon && (
              <p className="dk-hint">
                Submitting and clipping here require the posting bot.{availability.reason ? ` ${availability.reason}` : ''}
              </p>
            )}
          </>
        )}
      </main>
      {adding && (
        <PastedCampaignSheet onClose={() => setAdding(false)} onSaved={() => {
          setActBanner(null)
          setStanding(null)
          setSource('')
          setSearch('')
          refreshAfterChange()
          void loadProfit()
        }} />
      )}
      {ending && (
        <EndPastedCampaignSheet id={ending.botId} title={ending.title} onClose={() => setEnding(null)} onEnded={() => {
          setEnding(null)
          setActBanner({ ok: true, text: 'Campaign ended.' })
          refreshAfterChange()
          void loadProfit()
        }} />
      )}
      {open && (
        <CampaignSheet
          key={open.id}
          row={open}
          now={now}
          name={(id) => accountName(id, status)}
          market={market}
          marketError={marketError}
          marketBusy={marketBusy}
          go={go}
          busyKey={actBusy}
          onAct={handleCampaignAct}
          onTurnOnMarketplace={handleTurnOnMarketplace}
          remoteOnly={remoteOnly}
          savedOwnSources={ownSourcesByCampaign[open.botId]}
          onSaveOwnSources={handleSaveOwnSources}
          onRefreshDesk={() => feed.read()}
          onClipCampaign={onClipCampaign}
          onClose={() => setOpenId(null)}
        />
      )}
    </Shell>
  )
}
