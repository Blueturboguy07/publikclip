// The chat screen (CHAT-1, CHAT-2, CHAT-14, CHAT-19).
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { flushSync } from 'react-dom'
import { openUrl } from '@tauri-apps/plugin-opener'
import { ConnectDialog } from '../accounts/ConnectDialog'
import { useBotApp } from '../accounts/useBotApp'
import { api } from '../api'
import { openSettings } from '../components/settingsStore'
import { PastedCampaignSheet } from '../components/PastedCampaignSheet'
import { Btn, Icon, TopBar } from '../desk/ui'
import type { Go } from '../desk/ui'
import type { DeskFeed } from '../desk/useDesk'
import type { Market } from '../desk/useMarket'
import { mediaUrl } from '../editor/bridge'
import type { JobSummary, LoopOverview, MarketplaceClipResult } from '../types'
import type { Deps, Offer } from './actions'
import { createAdapter } from './adapter'
import { BlockView } from './Blocks'
import type { BlockContext } from './Blocks'
import { AiChatController } from './controller'
import { buildData } from './data'
import { STARTERS } from './local'
import type { Message } from './types'
import './aiChat.css'

let shared: AiChatController | null = null
/** one conversation for the whole run, so a turn goes on while another screen is open */
const controller = () => (shared ??= new AiChatController(createAdapter()))

/** the answer arrives word by word */
function useReveal(text: string, on: boolean) {
  const still = typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches
  const [shown, setShown] = useState(on && !still ? 0 : Infinity)
  const words = useMemo(() => text.split(/(?<=\s)/), [text])
  useEffect(() => {
    if (shown >= words.length) return
    const t = window.setTimeout(() => setShown((n) => n + 2), 30)
    return () => window.clearTimeout(t)
  }, [shown, words.length])
  return { text: shown >= words.length ? text : words.slice(0, shown).join(''), done: shown >= words.length }
}

function Answer({ m, fresh, running, ctx, onGrow, onRetry }: { m: Message; fresh: boolean; running: boolean; ctx: BlockContext; onGrow: () => void; onRetry: (text: string) => void }) {
  const { text, done } = useReveal(m.text, fresh)
  useEffect(() => {
    if (fresh) onGrow()
  }, [fresh, text, done, onGrow])
  return (
    <div className="aic-turn aic-answer">
      {m.steps.map((s, i) => (
        <p key={i} className={`aic-tool aic-tool-${s.status}`}>
          <Icon name={s.status === 'failed' ? 'alert' : 'check'} />
          {s.label}{s.status === 'failed' ? ', failed' : ''}
        </p>
      ))}
      {running && <p className="aic-tool aic-tool-running"><i aria-hidden="true" />Thinking</p>}
      {text && <p className="aic-text">{text}</p>}
      {done && m.blocks.map((b, i) => <BlockView key={i} block={b} ctx={ctx} />)}
      {m.stopped && <p className="aic-tool"><Icon name="close" />Stopped</p>}
      {m.error && (
        <div className="aic-error" role="alert">
          <p><Icon name="alert" />{m.error.text}</p>
          <div className="aic-acts">
            <Btn icon="refresh" disabled={ctx.busy} onClick={() => onRetry(m.error!.retry)}>Try again</Btn>
            {m.error.connect && <Btn icon="settings" data-action="connect_ai" onClick={ctx.deps.connectAi}>Connect AI</Btn>}
            {m.error.topUp && /^https:\/\//.test(m.error.topUp) && <Btn icon="open" onClick={() => void openUrl(m.error!.topUp!).catch(() => undefined)}>Add credit</Btn>}
          </div>
        </div>
      )}
    </div>
  )
}

export default function AiChat({ feed, market, go, onClipCampaign }: {
  feed: DeskFeed
  market: Market
  go: Go
  onClipCampaign: (campaignId: string, captions?: string) => Promise<MarketplaceClipResult>
}) {
  const chat = controller()
  const snap = useSyncExternalStore(chat.subscribe, chat.getSnapshot)
  const { accounts } = useBotApp()
  const [reels, setReels] = useState<LoopOverview | null>(null)
  const [jobs, setJobs] = useState<JobSummary[]>([])
  const [draft, setDraft] = useState('')
  const [adding, setAdding] = useState(false)
  const [connecting, setConnecting] = useState(false)
  const scroll = useRef<HTMLDivElement>(null)
  const box = useRef<HTMLTextAreaElement>(null)
  /** follow the newest line unless the owner scrolled up to read */
  const follow = useRef(true)
  const { readCampaigns, readEarnings } = market

  const data = useMemo(
    () =>
      buildData({
        status: feed.status,
        market: market.campaigns?.campaigns ?? [],
        reels,
        submissions: market.earnings?.submissions ?? [],
        accounts,
        otherAccounts: feed.otherComputer?.configured ? feed.otherComputer.accounts : undefined,
        now: feed.now,
        problem: feed.problem,
        fileUrl: mediaUrl
      }),
    [feed.status, feed.otherComputer, feed.now, feed.problem, market.campaigns, market.earnings, reels, accounts]
  )
  chat.data = data
  chat.onRead = (answer) => flushSync(() => feed.take?.(answer))

  const readFeed = feed.read
  useEffect(() => {
    readFeed()
  }, [readFeed])

  useEffect(() => {
    void chat.load()
    void readCampaigns()
    void readEarnings()
    api.igOverview().then(setReels).catch(() => undefined)
    box.current?.focus()
  }, [chat, readCampaigns, readEarnings])

  // a tap whose result nobody saw is settled from what is read now
  const unsettled = Object.values(snap.actions).some((a) => a.status === 'unknown')
  useEffect(() => {
    if (unsettled) api.listJobs().then(setJobs).catch(() => undefined)
  }, [unsettled, feed.status])
  useEffect(() => {
    if (unsettled) void chat.settle(data, jobs)
  }, [chat, unsettled, data, jobs])

  const toEnd = useCallback(() => {
    const el = scroll.current
    if (el && follow.current) el.scrollTop = el.scrollHeight
  }, [])

  const last = snap.messages[snap.messages.length - 1]
  useEffect(() => {
    if (snap.messages.length) toEnd()
  }, [snap.messages.length, last?.steps.length, last?.blocks.length, snap.busy, toEnd])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !document.querySelector('dialog[open]')) chat.stop()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [chat])

  const send = async (text: string, again = false) => {
    follow.current = true
    if (!(await chat.send(text, again))) return false
    return true
  }

  const submit = () => {
    const text = draft.trim()
    if (!text || snap.busy) return
    setDraft('')
    void send(text).then((ok) => !ok && setDraft(text))
    box.current?.focus()
  }

  const deps: Deps = {
    clipCampaign: onClipCampaign,
    addCampaign: () => setAdding(true),
    connectAccount: () => setConnecting(true),
    connectAi: () => openSettings('ai'),
    changed: () => {
      feed.readAfterChange?.()
      void readCampaigns()
    }
  }

  const ctx: BlockContext = {
    data,
    jobs,
    deps,
    actions: snap.actions,
    act: (offer: Offer) => void chat.act(offer),
    say: (text) => void send(text),
    busy: snap.busy
  }

  const empty = snap.loaded && snap.messages.length === 0
  /** CHAT-13: the opening overview says why instead of showing old numbers */
  const down = feed.problem && feed.errorCode !== 'no_accounts' ? { why: feed.problem, retry: feed.read } : undefined

  return (
    <div className="dk aic">
      <TopBar here="home" go={go} chatActive>
        <Btn icon="edit" title="New chat" onClick={() => void chat.newChat()} disabled={!snap.messages.length}>New chat</Btn>
      </TopBar>
      <div
        className="aic-scroller"
        ref={scroll}
        onScroll={(e) => {
          const el = e.currentTarget
          follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80
        }}
      >
        <main className="aic-column" role="log" aria-label="Conversation" aria-busy={snap.busy}>
          {empty && (
            <div className="aic-turn aic-answer">
              <p className="aic-text">Here is where things stand. Ask about clips, accounts, campaigns or money, or paste a campaign link.</p>
              <BlockView block={{ type: 'overview' }} ctx={{ ...ctx, down }} />
              <BlockView block={{ type: 'choices', options: STARTERS }} ctx={ctx} />
            </div>
          )}
          {snap.messages.map((m) =>
            m.role === 'user' ? (
              <div key={m.id} className="aic-turn aic-user">
                <p>{m.text}</p>
                {/* only a changed saved file puts blocks here; a refused one still shows as a line (CHAT-16) */}
                {m.blocks.map((b, i) => <BlockView key={i} block={b} ctx={ctx} />)}
              </div>
            ) : (
              <Answer key={m.id} m={m} fresh={snap.fresh === m.id} running={snap.busy && m.id === last?.id} ctx={ctx} onGrow={toEnd} onRetry={(text) => void send(text, true)} />
            )
          )}
        </main>
      </div>
      <footer className="aic-composer">
        <div className="aic-column">
          {snap.noAi && (
            <div className="aic-noai" role="status">
              <p><Icon name="alert" />No AI: {snap.noAi} Campaigns, money, accounts, views and clips still work.</p>
              <Btn icon="settings" data-action="connect_ai" onClick={deps.connectAi}>Connect AI</Btn>
              <Btn icon="refresh" aria-label="Check the AI again" onClick={() => void chat.checkAi()} />
            </div>
          )}
          {snap.notice && <p className="aic-note aic-note-failed" role="alert"><Icon name="alert" />{snap.notice}</p>}
          <form
            className="aic-form"
            onSubmit={(e) => {
              e.preventDefault()
              submit()
            }}
          >
            <textarea
              ref={box}
              rows={1}
              value={draft}
              aria-label="Message"
              placeholder="Ask, or paste a campaign link"
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                  e.preventDefault()
                  submit()
                }
              }}
            />
            {snap.busy ? (
              <Btn icon="close" onClick={() => chat.stop()}>Stop</Btn>
            ) : (
              <Btn icon="send" main type="submit" disabled={!draft.trim()}>Send</Btn>
            )}
          </form>
        </div>
      </footer>
      {adding && (
        <PastedCampaignSheet
          onClose={() => setAdding(false)}
          onSaved={() => {
            setAdding(false)
            deps.changed()
          }}
        />
      )}
      {connecting && <ConnectDialog onClose={() => setConnecting(false)} />}
    </div>
  )
}
