import { useState } from 'react'
import type { ReactNode } from 'react'
import { fmtAge } from '../desk/model'
import type { Desk } from '../desk/model'
import { Btn as DeskBtn, Icon } from '../desk/ui'
import type { Go, IconName, Screen } from '../desk/ui'
import type { DeskFeed } from '../desk/useDesk'
import { AccBtn as Btn } from './AccBtn'
import { isPostingOn } from './bridge'
import type { Account, BotInfo } from './bridge'
import { PostingConfirmDialog } from './PostingConfirmDialog'
import { markPostingConfirmed, startBot, stopBot, useBotApp } from './useBotApp'
import './accounts.css'

export interface TopBarBotsModel {
  remote: { text: string; light: 'led-on' | 'led-err' | 'led-off' } | null
  local: {
    running: boolean | null
    text: string
    light: 'led-on' | 'led-off'
  } | null
  fallback: { text: string; light: 'led-off' } | null
}

const runWord = (running: boolean | null) => (running === null ? 'Unknown' : running ? 'Running' : 'Stopped')

/**
 * Pure disambiguation rule for top-bar bot status (AU7):
 * - Both remote bot and local bot on this computer exist:
 *     "Remote bot, <age>" and "This computer: running|stopped"
 * - Only remote bot exists:
 *     "Bot reported <age>" (no local indicator)
 * - Only local bot on this computer exists:
 *     "Running" or "Stopped" (no remote indicator)
 * - Neither exists:
 *     "Reading the bot" or "Not connected"
 */
export function describeTopBarBots({
  remoteDesk,
  localBot,
  remotePhase = 'ok',
  localPhase,
  reading,
  now
}: {
  remoteDesk: Desk | null
  localBot: BotInfo
  remotePhase?: 'first' | 'ok' | 'failed'
  localPhase: 'loading' | 'ready' | 'failed'
  reading: boolean
  now: number
}): TopBarBotsModel {
  const hasRemote = remoteDesk !== null
  const hasLocal = localPhase !== 'loading' && localBot.installed

  const remoteLight: 'led-on' | 'led-err' | 'led-off' =
    !remoteDesk || remotePhase !== 'ok'
      ? 'led-off'
      : remoteDesk.stale || remoteDesk.running === false
        ? 'led-err'
        : 'led-on'

  if (hasRemote && hasLocal) {
    return {
      remote: { text: `Remote bot, ${fmtAge(remoteDesk.at, now)}`, light: remoteLight },
      local: {
        running: localBot.running,
        text: `This computer: ${runWord(localBot.running).toLowerCase()}`,
        light: localBot.running ? 'led-on' : 'led-off'
      },
      fallback: null
    }
  }

  if (hasRemote) {
    return {
      remote: { text: `Bot reported ${fmtAge(remoteDesk.at, now)}`, light: remoteLight },
      local: null,
      fallback: null
    }
  }

  if (hasLocal) {
    return {
      remote: null,
      local: {
        running: localBot.running,
        text: runWord(localBot.running),
        light: localBot.running ? 'led-on' : 'led-off'
      },
      fallback: null
    }
  }

  return {
    remote: null,
    local: null,
    fallback: { text: reading ? 'Reading the bot' : 'Not connected', light: 'led-off' }
  }
}

/**
 * Determine whether feed.desk represents a remote bot separate from this computer's local bot.
 * When desk_read loaded this computer's own status.json, its timestamp matches bot_status.desk.time.
 */
export function resolveRemoteDesk(feed: DeskFeed, localDeskTime: string | null | undefined): Desk | null {
  if (!feed.desk) return null
  if (feed.source === 'local') return null
  if (localDeskTime && feed.status?.time && feed.status.time === localDeskTime) {
    return null
  }
  return feed.desk
}

/**
 * Top-bar bot status & control (AU7): disambiguates remote vs this-computer bot.
 */
export function BotControl({ feed }: { feed?: DeskFeed }) {
  const { phase, bot, desk: localDesk, accounts, busy, postingConfirmed } = useBotApp()
  const [confirmAccounts, setConfirmAccounts] = useState<Account[] | null>(null)

  const handleStart = () => {
    const postingTargets = accounts.filter((a) => a.active && isPostingOn(a))
    if (!postingConfirmed && postingTargets.length > 0) {
      setConfirmAccounts(postingTargets)
      return
    }
    void startBot()
  }

  const confirmAndStart = async () => {
    markPostingConfirmed()
    setConfirmAccounts(null)
    await startBot()
  }

  const isBusy = busy === 'bot'

  if (!feed) {
    if (phase === 'loading' || !bot.installed) return null
    return (
      <>
        <div className="acc-bot" role="status" aria-label="Local bot status">
          <span className={`led ${bot.running ? 'led-on' : 'led-off'}`} aria-hidden="true" />
          <span className="acc-bot-state">{runWord(bot.running)}</span>
          {bot.running ? (
            <Btn className="acc-bot-btn" disabled={isBusy} onClick={() => void stopBot()}>
              {isBusy ? 'Stopping...' : 'Stop'}
            </Btn>
          ) : (
            <Btn className="acc-bot-btn" main disabled={isBusy} onClick={handleStart}>
              {isBusy ? 'Starting...' : 'Start'}
            </Btn>
          )}
        </div>
        {confirmAccounts && (
          <PostingConfirmDialog
            accounts={confirmAccounts}
            busy={isBusy}
            onConfirm={() => void confirmAndStart()}
            onClose={() => setConfirmAccounts(null)}
          />
        )}
      </>
    )
  }

  const remoteDesk = resolveRemoteDesk(feed, localDesk?.time)
  const model = describeTopBarBots({
    remoteDesk,
    remotePhase: feed.phase,
    localBot: bot,
    localPhase: phase,
    reading: feed.reading,
    now: feed.now
  })

  return (
    <>
      <div className="acc-bar-bots">
        {model.remote && (
          <div className="dk-live acc-bot-remote" role="status">
            <span className={`led ${model.remote.light}`} aria-hidden="true" />
            <span>{model.remote.text}</span>
          </div>
        )}

        {model.local && (
          <div
            className={model.remote ? 'acc-bot acc-bot-split' : 'acc-bot'}
            role="status"
            aria-label="This computer bot status"
          >
            <span className={`led ${model.local.light}`} aria-hidden="true" />
            <span className="acc-bot-state">{model.local.text}</span>
            {model.local.running ? (
              <Btn className="acc-bot-btn" disabled={isBusy} onClick={() => void stopBot()}>
                {isBusy ? 'Stopping...' : 'Stop'}
              </Btn>
            ) : (
              <Btn className="acc-bot-btn" main disabled={isBusy} onClick={handleStart}>
                {isBusy ? 'Starting...' : 'Start'}
              </Btn>
            )}
          </div>
        )}

        {model.fallback && (
          <div className="dk-live" role="status">
            <span className={`led ${model.fallback.light}`} aria-hidden="true" />
            <span>{model.fallback.text}</span>
          </div>
        )}
      </div>

      {confirmAccounts && (
        <PostingConfirmDialog
          accounts={confirmAccounts}
          busy={isBusy}
          onConfirm={() => void confirmAndStart()}
          onClose={() => setConfirmAccounts(null)}
        />
      )}
    </>
  )
}

const HOME_NAV: { id: Screen; label: string; icon: IconName }[] = [
  { id: 'home', label: 'Home', icon: 'home' },
  { id: 'clips', label: 'Clips', icon: 'clips' },
  { id: 'campaigns', label: 'Campaigns', icon: 'target' },
  { id: 'research', label: 'Research', icon: 'research' },
  { id: 'studio', label: 'Studio', icon: 'cut' }
]

/**
 * Shell layout for Home with disambiguated remote/local bot status in the top bar (AU7),
 * keeping app/src/desk/ui.tsx untouched.
 */
export function HomeShell({ go, feed, children }: { go: Go; feed: DeskFeed; children: ReactNode }) {
  const { desk, problem, reading, read } = feed
  return (
    <div className="dk">
      <header className="dk-bar">
        <span className="rail-logo">publikclip</span>
        <nav className="dk-nav" aria-label="Screens">
          {HOME_NAV.map(({ id, label, icon }) => (
            <button key={id} type="button" aria-current={id === 'home' ? 'page' : undefined} onClick={() => go(id)}>
              <Icon name={icon} />
              {label}
            </button>
          ))}
        </nav>
        <div className="acc-bar-right">
          <BotControl feed={feed} />
          <DeskBtn icon="refresh" onClick={read} disabled={reading} aria-label="Read again" />
        </div>
      </header>
      {problem && desk && (
        <div className="dk-problem dk-problem-act" role="alert">
          <p>{problem} Showing the last read.</p>
          <DeskBtn icon="refresh" onClick={read} disabled={reading}>
            {reading ? 'Reading' : 'Try again'}
          </DeskBtn>
        </div>
      )}
      {children}
    </div>
  )
}
