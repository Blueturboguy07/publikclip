import { useState } from 'react'
import type { ReactNode } from 'react'
import { Btn as DeskBtn, TopBar } from '../desk/ui'
import type { Go } from '../desk/ui'
import type { DeskFeed } from '../desk/useDesk'
import { AccBtn as Btn } from './AccBtn'
import { BotState, runWord } from './BotState'
import { canPost, isPostingOn } from './bridge'
import type { Account } from './bridge'
import { PostingConfirmDialog } from './PostingConfirmDialog'
import { applyPostingChoices, clearBotAppError, pauseBot, resumeBot, startBot, stopBot, useBotApp } from './useBotApp'
import './accounts.css'

export { describeTopBarBots, resolveRemoteDesk } from './BotState'
export type { TopBarBotsModel } from './BotState'

/**
 * The one way to start the posting bot (UX6, UX8): a direct start when posting was confirmed for an account,
 * else the confirmation with the ready accounts ticked. Every start button uses it, and shows `dialog`.
 */
export function useBotStart(): { start: () => void; dialog: ReactNode } {
  const { accounts, busy, error, postingConfirmed } = useBotApp()
  const [confirmAccounts, setConfirmAccounts] = useState<Account[] | null>(null)
  // Every account the bot could post to is named, also one whose sign-in is unread or has to be renewed.
  const readyAccounts = accounts.filter((a) => canPost(a) || isPostingOn(a))

  const start = () => {
    const postingTargets = readyAccounts.filter((a) => a.active && canPost(a) && isPostingOn(a))
    if ((!postingConfirmed || postingTargets.length === 0) && readyAccounts.length > 0) {
      clearBotAppError()
      setConfirmAccounts(readyAccounts)
      return
    }
    void startBot()
  }

  const confirmAndStart = async (selectedIds: string[]) => {
    if (confirmAccounts && await applyPostingChoices(confirmAccounts, selectedIds, true)) setConfirmAccounts(null)
  }

  const dialog = confirmAccounts && (
    <PostingConfirmDialog
      mode="start-bot"
      accounts={confirmAccounts}
      error={error}
      busy={busy === 'bot' || Boolean(busy && busy.startsWith('set:'))}
      onConfirm={(ids) => void confirmAndStart(ids)}
      onClose={() => setConfirmAccounts(null)}
    />
  )
  return { start, dialog }
}

/**
 * Top-bar bot status & control (AU7): disambiguates remote vs this-computer bot.
 */
export function BotControl({ feed }: { feed?: DeskFeed }) {
  const { phase, bot, desk: localDesk, accounts, busy } = useBotApp()
  const botStart = useBotStart()

  const readyAccounts = accounts.filter(canPost)
  const isPaused = Boolean(
    bot.paused_by_hand || localDesk?.paused || (feed?.source === 'local' && feed?.status?.paused)
  )
  const isBusy = busy === 'bot' || Boolean(busy && busy.startsWith('set:'))
  const hasAccount = readyAccounts.length > 0
  const restartError =
    typeof bot.restart_error === 'string' && bot.restart_error.trim() ? bot.restart_error.trim() : null
  const startButton = (hasAccount || Boolean(restartError)) && (
    <Btn className="acc-bot-btn" main disabled={isBusy} onClick={botStart.start}>
      {isBusy ? 'Starting...' : 'Start posting bot'}
    </Btn>
  )

  const runningControls = (
    <span className="ux-bot-acts">
      {isPaused ? (
        <Btn className="acc-bot-btn" main title="Resume" disabled={isBusy} onClick={() => void resumeBot()}>
          {isBusy ? 'Resuming...' : 'Resume'}
        </Btn>
      ) : (
        <Btn className="acc-bot-btn" title="Pause" disabled={isBusy} onClick={() => void pauseBot()}>
          {isBusy ? 'Pausing...' : 'Pause'}
        </Btn>
      )}
      <Btn className="acc-bot-btn" title="Stop" disabled={isBusy} onClick={() => void stopBot()}>
        {isBusy ? 'Stopping...' : 'Stop'}
      </Btn>
    </span>
  )

  if (!feed) {
    if (phase === 'loading' || !bot.installed) return null
    return (
      <>
        <div className="acc-bot" role="status" aria-label="Local bot status">
          <span
            className={`led ${restartError ? 'led-err' : bot.running && !isPaused ? 'led-on' : 'led-off'}`}
            aria-hidden="true"
          />
          <span className="acc-bot-state">{restartError ? 'Restart failed' : runWord(bot.running, isPaused)}</span>
          {restartError && (
            <span className="acc-bot-err" role="alert" title={restartError}>
              {restartError}
            </span>
          )}
          {bot.running ? runningControls : startButton}
        </div>
      {botStart.dialog}
      </>
    )
  }

  return (
    <>
      <BotState feed={feed} controls={bot.running ? runningControls : startButton} />
      {botStart.dialog}
    </>
  )
}

export function HomeShell({ go, feed, children }: { go: Go; feed: DeskFeed; children: ReactNode }) {
  const { desk, problem, reading, read } = feed
  return (
    <div className="dk">
      <TopBar here="home" go={go}>
        <BotControl feed={feed} />
        <DeskBtn icon="refresh" ghost onClick={read} disabled={reading} aria-label="Read again" />
      </TopBar>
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
