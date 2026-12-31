import { useCallback, useEffect, useRef, useState } from 'react'
import { invoke } from '@tauri-apps/api/core'
import { isTauriRuntime } from '../editor/bridge'
import type { FormEvent } from 'react'
import { Sheet } from '../desk/ui'
import type { BotAnswer } from '../types'
import type { Account, Platform } from './bridge'
import { AccBtn as Btn } from './AccBtn'
import { PlatformMark, platformLabel } from './PlatformMark'
import { refreshBotApp, useBotApp } from './useBotApp'
import './connect-setup.css'

const SOCIALS: Platform[] = ['youtube', 'instagram', 'tiktok']
const MARKETS = [
  { id: 'clipster', name: 'Clipster' },
  { id: 'vyro', name: 'Vyro' },
  { id: 'tryshoot', name: 'Try Shoot' },
  { id: 'promotefun', name: 'Promote.fun' },
  { id: 'contentrewards', name: 'Content Rewards' },
] as const
const MARKET_ALIASES: Record<string, Market> = {
  clipster: 'clipster',
  vyro: 'vyro',
  tryshoot: 'tryshoot',
  shoot: 'tryshoot',
  promotefun: 'promotefun',
  promote: 'promotefun',
  contentrewards: 'contentrewards',
}
const normMarket = (m: string): Market | null => MARKET_ALIASES[m.trim().toLowerCase()] ?? null
type Market = (typeof MARKETS)[number]['id']
type Target = Platform | Market
type AttemptStatus = 'signing_in' | 'code_needed' | 'needs_you' | 'tab_open' | 'connected' | 'failed' | 'stopped'
interface Attempt {
  session: string
  target: Target
  existing?: string | null
  kind?: 'link'
  status: AttemptStatus
  detail: string
  updated_at?: string
  account?: { id: string; handle: string; platform: Platform }
}
interface Link {
  market: Market
  account: string
  handle: string
  platform: Platform
  status: 'linking' | 'needs_you' | 'connected' | 'pending'
  action?: 'signin' | 'link' | 'retry' | 'restore' | 'market_signin' | 'edit_profile' | 'provider_signin'
  detail: string
}
interface Run {
  id: string
  status: 'awaiting_approval' | 'running' | 'stopping' | 'paused' | 'needs_you' | 'done'
  detail: string
  links: Record<string, Link>
  updated_at?: string
  markets?: Market[]
  attempts?: string[]
}
interface Progress {
  run: Run | null
  attempts: Attempt[]
}
interface Card {
  id: Target
  name: string
  account?: Account
}

const EMPTY: Progress = { run: null, attempts: [] }
const STATE_TEXT: Record<AttemptStatus, string> = {
  signing_in: 'Signing in',
  code_needed: 'Enter the code',
  needs_you: 'Needs you',
  tab_open: 'Tab open',
  connected: 'Done',
  failed: 'Failed',
  stopped: 'Stopped',
}
const LIVE: ReadonlySet<AttemptStatus> = new Set(['signing_in', 'code_needed', 'needs_you', 'tab_open'])
const cardKey = (id: Target, account?: string | null) => account || id
const marketName = (market: Market) => MARKETS.find((m) => m.id === market)?.name ?? market
const DEFAULT_MARKETS: Market[] = ['clipster', 'vyro', 'tryshoot', 'promotefun']

function fixed<T = object>(verb: string, args: string[] = []): Promise<BotAnswer<T>> {
  return invoke<BotAnswer<T>>('bot_app', { verb, args })
}
function local<T = object>(request: Record<string, unknown>): Promise<BotAnswer<T>> {
  return invoke<BotAnswer<T>>('connect_local', { request })
}
function input(form: HTMLFormElement, name: string): HTMLInputElement | null {
  return form.elements.namedItem(name) as HTMLInputElement | null
}

export function ConnectEverythingButton({ onDone }: { onDone?: () => void }) {
  const [open, setOpen] = useState(false)
  if (!isTauriRuntime()) return null
  return (
    <>
      <Btn onClick={() => setOpen(true)}>Connect everything</Btn>
      {open && <SetupSheet onClose={() => { setOpen(false); onDone?.() }} />}
    </>
  )
}

function SetupSheet({ onClose }: { onClose: () => void }) {
  return (
    <Sheet title="Connect accounts" wide="wide" onClose={onClose}>
      {(close) => (
        <div className="acc-sheet">
          <div className="acc-sheet-head"><h2>Connect accounts</h2><Btn onClick={close}>Close</Btn></div>
          <ConnectSetup />
        </div>
      )}
    </Sheet>
  )
}

interface Props {
  existing?: Account | null
  onConnected?: (account: Account) => void
  onSwitch?: (account: Account) => void
  onDone?: () => void
}

export function ConnectSetup({ existing, onConnected, onSwitch, onDone }: Props) {
  const { accounts, preparing, otherComputer } = useBotApp()
  const [progress, setProgress] = useState<Progress>(EMPTY)
  const [busy, setBusy] = useState(false)
  const [pending, setPending] = useState<Record<string, boolean>>({})
  const [error, setError] = useState<string | null>(null)
  const [marketOpen, setMarketOpen] = useState(false)
  const [addAnother, setAddAnother] = useState(false)
  const [markets, setMarkets] = useState<Market[]>(DEFAULT_MARKETS)
  const loadedSelection = useRef(false)
  const forms = useRef(new Map<string, HTMLFormElement>())
  const mentioned = useRef(new Set<string>())
  const onConnectedRef = useRef(onConnected)
  onConnectedRef.current = onConnected

  const refresh = useCallback(async () => {
    const res = await fixed<Progress>('connect-run-status')
    if (!res.ok) {
      if (res.code !== 'bot_preparing') setError(res.error)
      return
    }
    if (!Array.isArray(res.attempts)) {
      setError('Update the bot to use account setup.')
      return
    }
    const normAttempts = res.attempts.map((a) => {
      const m = normMarket(String(a.target))
      return m ? { ...a, target: m } : a
    })
    const normRun = res.run ? {
      ...res.run,
      markets: Array.from(new Set((res.run.markets ?? []).map((m) => normMarket(String(m))).filter((m): m is Market => m !== null))),
      links: Object.fromEntries(Object.entries(res.run.links ?? {}).map(([k, row]) => {
        const m = normMarket(String(row.market))
        return m ? [`${m}:${row.account}`, { ...row, market: m }] : [k, row]
      })),
    } : null
    setProgress({ run: normRun, attempts: normAttempts })
    if (!loadedSelection.current) {
      if (normRun?.markets?.length) setMarkets(normRun.markets)
      loadedSelection.current = true
      res.attempts.filter((row) => row.account).forEach((row) => mentioned.current.add(row.session))
      return
    }
    const done = res.attempts.filter((row) => row.account && !mentioned.current.has(row.session))
    if (!done.length) return
    done.forEach((row) => mentioned.current.add(row.session))
    await refreshBotApp()
    if (onConnectedRef.current) {
      const fresh = await fixed<{ accounts: Account[] }>('status')
      if (fresh.ok) {
        for (const row of done) {
          const account = fresh.accounts.find((a) => a.id === row.account?.id)
          if (account && (!existing || existing.id === account.id)) onConnectedRef.current(account)
        }
      }
    }
  }, [existing?.id])

  useEffect(() => {
    let active = true
    let timer: number | undefined
    const tick = async () => {
      try {
        await refresh()
      } catch {
        if (active) setError('Could not read setup progress.')
      } finally {
        if (active) timer = window.setTimeout(() => void tick(), 950)
      }
    }
    void tick()
    return () => { active = false; window.clearTimeout(timer) }
  }, [refresh])

  const socialCard = (p: Platform, a?: Account): Card => ({ id: p, name: platformLabel(p), account: a })
  const elsewhere = (otherComputer?.configured ? otherComputer.accounts : []).filter((a) =>
    a.state === 'connected' && a.active_on_remote && SOCIALS.includes(a.platform as Platform)
    && !accounts.some((mine) => mine.platform === a.platform && mine.handle.replace(/^@+/, '').toLowerCase() === (a.handle ?? '').replace(/^@+/, '').toLowerCase()))
  const social = existing ? [socialCard(existing.platform, existing)] : SOCIALS.flatMap((platform) => {
    const rows = accounts.filter((a) => a.platform === platform)
    const known = rows.map((a) => socialCard(platform, a))
    return (rows.length || elsewhere.some((a) => a.platform === platform)) && !addAnother ? known : [...known, socialCard(platform)]
  })
  const selected = MARKETS.filter((m) => markets.includes(m.id))
  const linkTab = (row: Link) =>
    progress.attempts.find((a) => a.kind === 'link' && a.target === row.market && a.existing === row.account)
  // An open tab speaks first; after that, whichever of the closed tab and the last setup run is newer.
  const issueDetail = (row: Link) => {
    const tab = linkTab(row)
    if (!tab) return row.detail
    const older = tab.updated_at && progress.run?.updated_at && tab.updated_at < progress.run.updated_at
    return !LIVE.has(tab.status) && older ? row.detail : tab.detail
  }
  const latest = (card: Card) => [...progress.attempts].reverse().find((attempt) =>
    !attempt.kind && attempt.target === card.id && (
      (attempt.existing ?? null) === (card.account?.id ?? null) || (!!card.account && attempt.account?.id === card.account.id)
    )
  )
  const effective = (card: Card) => {
    const row = latest(card)
    if (row?.status === 'connected' && card.account && ['sign_in_again', 'wrong_account'].includes(card.account.state)) return undefined
    return row
  }

  const startCard = async (card: Card, manual: boolean, form?: HTMLFormElement) => {
    const key = cardKey(card.id, card.account?.id)
    const loginField = form && input(form, 'login')
    const passwordField = form && input(form, 'secret')
    const handle = form && input(form, 'handle')?.value.trim()
    const login = loginField?.value.trim()
    const password = passwordField?.value
    const newAccount = !!(form && input(form, 'fresh')?.checked)
    if (!manual && !login) return null
    if (!manual && form && !form.reportValidity()) return null
    if (passwordField) passwordField.value = ''
    if (loginField) loginField.value = ''
    const session = crypto.randomUUID()
    setPending((state) => ({ ...state, [key]: true }))
    try {
      const res = await local({
        kind: 'sign_in', target: card.id, session, accountId: card.account?.id, manual, ...(newAccount ? { newAccount } : {}),
        ...(manual ? {} : { handle: handle || undefined, login, password: password || undefined }),
      })
      if (!res.ok) { setError(res.error); return null }
      return session
    } catch {
      setError('Could not start sign-in.')
      return null
    } finally {
      setPending((state) => ({ ...state, [key]: false }))
    }
  }

  const act = async <T,>(call: () => Promise<BotAnswer<T>>) => {
    setError(null)
    try {
      const res = await call()
      if (res.ok) await refresh()
      else setError(res.error)
      return res.ok
    } catch {
      setError('Could not update account setup.')
      return false
    }
  }

  const open = (card: Card) => {
    const row = effective(card)
    if (row && LIVE.has(row.status)) {
      void act(() => fixed('connect-signin-control', ['--session', row.session, '--action', 'open']))
    } else {
      setError(null)
      void startCard(card, true, forms.current.get(cardKey(card.id, card.account?.id))).then(() => refresh())
    }
  }

  const bulk = async (resume: boolean) => {
    setBusy(true)
    setError(null)
    try {
      const cards: Card[] = [...social, ...selected]
      const withInputs = cards.filter((card) => {
        const form = forms.current.get(cardKey(card.id, card.account?.id))
        return form && ['login', 'secret', 'handle'].some((name) => input(form, name)?.value)
      })
      if (withInputs.some((card) => !forms.current.get(cardKey(card.id, card.account?.id))?.reportValidity())) return
      const started = await Promise.all(withInputs.map((card) => startCard(card, false, forms.current.get(cardKey(card.id, card.account?.id)))))
      if (started.some((sid) => !sid)) return
      const waiting = progress.attempts.filter((a) => !a.kind && LIVE.has(a.status) &&
        (SOCIALS.includes(a.target as Platform) || markets.includes(a.target as Market))).map((a) => a.session)
      const sameMarkets = progress.run?.markets?.length === markets.length && progress.run.markets.every((m) => markets.includes(m))
      if (resume && sameMarkets && !started.length && !waiting.some((sid) => !progress.run?.attempts?.includes(sid))) {
        await act(() => fixed('connect-run-start'))
      } else {
        const attempts = [...waiting, ...started.filter((sid) => sid !== null)]
        await act(() => local({ kind: 'approve', attempts, markets }))
      }
    } finally {
      setBusy(false)
    }
  }

  const code = (event: FormEvent<HTMLFormElement>, attempt: Attempt) => {
    event.preventDefault()
    const field = input(event.currentTarget, 'code')
    const value = field?.value ?? ''
    if (field) field.value = ''
    void act(() => invoke<BotAnswer>('connect_local_code', { session: attempt.session, code: value }))
  }

  const renderCard = (card: Card) => {
    const key = cardKey(card.id, card.account?.id)
    const row = effective(card)
    const live = row && LIVE.has(row.status)
    const done = row?.status === 'connected' || !existing && card.account?.state === 'connected' && !row
    const waitingForStart = pending[key] && !live
    const title = card.account ? `${card.name} · @${card.account.handle.replace(/^@+/, '')}` : card.name
    const side = row?.status === 'needs_you' || row?.status === 'code_needed' || !live
    const socialTarget = SOCIALS.includes(card.id as Platform)
    return (
      <article className="connect-card" key={key} aria-label={title}>
        <div className="connect-card-title">
          {socialTarget && <PlatformMark platform={card.id as Platform} size={18} />}
          <strong>{title}</strong>
          {done && <span className="connect-done">Done</span>}
        </div>
        {row && !done && <p className="connect-detail" role={row.status === 'failed' ? 'alert' : 'status'}>{row.detail?.trim() || STATE_TEXT[row.status]}</p>}
        {waitingForStart && <p className="connect-detail" role="status">Signing in</p>}
        {done && row?.account && <p className="connect-detail">Connected as @{row.account.handle.replace(/^@+/, '')}</p>}
        {done && (row?.account || card.account) && onSwitch && <Btn onClick={() => {
          const account = card.account ?? accounts.find((a) => a.id === row?.account?.id)
          if (account) onSwitch(account)
        }}>Not this account? Switch</Btn>}
        {done && existing && onDone && <Btn main onClick={onDone}>Done</Btn>}
        {!done && (
          <div className="connect-methods">
            {!live && socialTarget && (
              <form ref={(el) => { if (el) forms.current.set(key, el); else forms.current.delete(key) }}
                autoComplete="off" onSubmit={(event) => {
                  event.preventDefault()
                  setError(null)
                  void startCard(card, false, event.currentTarget).then(() => refresh())
                }}>
                {!card.account && <label>Public handle<input name="handle" placeholder="@handle" required maxLength={64} /></label>}
                <label>Username or email<input
                  name="login" autoComplete="off" type="text" required maxLength={254}
                /></label>
                <label>Password<input
                  name="secret" type="password" autoComplete="new-password" required maxLength={1024}
                /></label>
                {!card.account && <label className="connect-fresh"><input name="fresh" type="checkbox" />Made this week</label>}
                <Btn main type="submit" disabled={pending[key] || busy || preparing}>Sign in</Btn>
              </form>
            )}
            {row?.status === 'code_needed' && (
              <form autoComplete="off" onSubmit={(event) => code(event, row)}>
                <label>One-time code<input name="code" type="password" inputMode="numeric"
                  pattern="[0-9]{4,10}" required maxLength={10} autoComplete="off" /></label>
                <Btn main type="submit">Send code</Btn>
              </form>
            )}
            {side && <div className="connect-manual"><Btn disabled={pending[key] || busy || preparing} onClick={() => open(card)}>Open the tab</Btn></div>}
            {live && <Btn disabled={busy} onClick={() => void act(
              () => fixed('connect-signin-control', ['--session', row.session, '--action', 'stop'])
            )}>Stop sign-in</Btn>}
          </div>
        )}
      </article>
    )
  }

  const run = progress.run
  const linking = run?.status === 'running' || run?.status === 'stopping'
  const issues = Object.values(run?.links ?? {}).filter((row) => row.status === 'needs_you')
  const complete = run?.status === 'done'
  const openIssue = (row: Link) => {
    if (row.action === 'signin') {
      const account = accounts.find((a) => a.id === row.account)
      if (account) open(socialCard(account.platform, account))
      return
    }
    if (row.action === 'market_signin') {
      open({ id: row.market, name: marketName(row.market) })
      return
    }
    const tab = linkTab(row)
    if (tab && LIVE.has(tab.status)) return
    void act(() => local({ kind: 'follow_up', target: row.market, accountId: row.account, session: crypto.randomUUID() }))
  }

  return (
    <div className="connect-setup" data-single={existing ? true : undefined}>
      {!existing && elsewhere.length > 0 && (
        <section className="connect-elsewhere" aria-label={`On ${otherComputer?.computer ?? 'the other computer'}`}>
          <strong>Connected on {otherComputer?.computer ?? 'the other computer'}</strong>
          <ul>{elsewhere.map((a) => <li key={a.id}><PlatformMark platform={a.platform} size={16} />{a.display_name}</li>)}</ul>
        </section>
      )}
      <div className="connect-cards">{social.map(renderCard)}</div>
      {!existing && (
        <>
          <div className="connect-options">
            <Btn aria-expanded={marketOpen} onClick={() => setMarketOpen(!marketOpen)}>{marketOpen ? 'Hide marketplaces' : 'Marketplace sign-in'}</Btn>
            {(accounts.length > 0 || elsewhere.length > 0) && <Btn onClick={() => setAddAnother(!addAnother)}>{addAnother ? 'Hide extra accounts' : 'Add another account'}</Btn>}
          </div>
          {(marketOpen || selected.some((m) => progress.attempts.some((row) => row.target === m.id && LIVE.has(row.status)))) && (
            <>
              <fieldset className="connect-markets">
                <legend>Marketplaces to link</legend>
                {MARKETS.map((market) => <label key={market.id}>
                  <input type="checkbox" checked={markets.includes(market.id)} disabled={linking}
                    onChange={(e) => setMarkets(e.target.checked ? [...markets, market.id] : markets.filter((m) => m !== market.id))} />
                  {market.name}
                </label>)}
              </fieldset>
              <div className="connect-cards">{selected.map(renderCard)}</div>
            </>
          )}
          <p className="connect-detail">Connect everything approves standard access on selected marketplaces and temporarily adds verification codes to profiles as needed.</p>
          <div className="connect-options">
            {linking
              ? <Btn onClick={() => void act(() => fixed('connect-run-stop'))} disabled={run?.status === 'stopping'}>Stop setup</Btn>
              : <Btn main disabled={busy || preparing} onClick={() => void bulk(run?.status === 'paused' || run?.status === 'needs_you')}>
                {run?.status === 'paused' || run?.status === 'needs_you' ? 'Continue setup' : 'Connect everything'}
              </Btn>}
            {run?.detail && <span className={complete ? 'connect-done' : 'connect-detail'} role="status">{run.detail}</span>}
          </div>
          {issues.length > 0 && <ul className="connect-issues" aria-label="Needs you">{issues.map((row) => (
            <li key={`${row.market}:${row.account}`}>
              <div><strong>{marketName(row.market)} · {platformLabel(row.platform)} @{row.handle}</strong>
                <p>{issueDetail(row)}</p>
              </div>
              {row.action === 'retry' || row.action === 'restore'
                ? <Btn disabled={linking || busy} onClick={() => void bulk(true)}>Continue setup</Btn>
                : <Btn disabled={linking || progress.attempts.some((a) => a.kind === 'link' && a.target === row.market && LIVE.has(a.status))}
                  onClick={() => openIssue(row)}>Open the tab</Btn>}
            </li>
          ))}</ul>}
        </>
      )}
      <p className="connect-detail">Your password and sign-in code stay in memory for this attempt. The browser saves your session.</p>
      {error && <p className="acc-inline-err" role="alert">{error}</p>}
    </div>
  )
}
