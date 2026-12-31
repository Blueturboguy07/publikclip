import type { ReactNode } from 'react'
import { fmtAge } from '../desk/model'
import type { Desk } from '../desk/model'
import type { DeskFeed } from '../desk/useDesk'
import { BotActivity } from './BotActivity'
import type { BotInfo } from './bridge'
import { useBotApp } from './useBotApp'
import './accounts.css'

export interface TopBarBotsModel {
  remote: { text: string; light: 'led-on' | 'led-err' | 'led-off' } | null
  local: {
    running: boolean | null
    text: string
    light: 'led-on' | 'led-err' | 'led-off'
    error?: string | null
  } | null
  fallback: { text: string; light: 'led-off' } | null
}

export const runWord = (running: boolean | null, paused = false) =>
  running === null ? 'Unknown' : !running ? 'Stopped' : paused ? 'Paused' : 'Running'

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

  const restartError =
    typeof localBot.restart_error === 'string' && localBot.restart_error.trim()
      ? localBot.restart_error.trim()
      : null
  const localLight: 'led-on' | 'led-err' | 'led-off' = restartError
    ? 'led-err'
    : localBot.running && !localBot.paused_by_hand
      ? 'led-on'
      : 'led-off'
  const localWord = restartError ? 'Restart failed' : runWord(localBot.running, Boolean(localBot.paused_by_hand))

  if (hasRemote && hasLocal) {
    return {
      remote: { text: `Remote bot, ${fmtAge(remoteDesk.at, now)}`, light: remoteLight },
      local: {
        running: localBot.running,
        text: `This computer: ${localWord.toLowerCase()}`,
        light: localLight,
        ...(restartError ? { error: restartError } : {})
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
        text: localWord,
        light: localLight,
        ...(restartError ? { error: restartError } : {})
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

/** The bot state in the top bar, the same on every screen (AU7). Home passes its buttons as `controls`. */
export function BotState({ feed, controls }: { feed: DeskFeed; controls?: ReactNode }) {
  const { phase, bot, desk: localDesk } = useBotApp()
  const isPaused = Boolean(
    bot.paused_by_hand || localDesk?.paused || (feed.source === 'local' && feed.status?.paused)
  )
  const model = describeTopBarBots({
    remoteDesk: resolveRemoteDesk(feed, localDesk?.time),
    remotePhase: feed.phase,
    localBot: isPaused ? { ...bot, paused_by_hand: true } : bot,
    localPhase: phase,
    reading: feed.reading,
    now: feed.now
  })

  return (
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
          {model.local.error && (
            <span className="acc-bot-err" role="alert" title={model.local.error}>
              {model.local.error}
            </span>
          )}
          <BotActivity feed={feed} />
          {controls}
        </div>
      )}

      {model.fallback && (
        <div className="dk-live" role="status">
          <span className={`led ${model.fallback.light}`} aria-hidden="true" />
          <span>{model.fallback.text}</span>
        </div>
      )}
    </div>
  )
}
