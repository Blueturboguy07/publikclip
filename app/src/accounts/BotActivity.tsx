import { fmtSlot } from '../desk/model'
import type { DeskFeed } from '../desk/useDesk'
import { useBotApp } from './useBotApp'

/** UX505: what this computer's running bot does next, shown in the top bar of every screen. */
export function BotActivity({ feed }: { feed?: DeskFeed }) {
  const { bot, desk: localDesk } = useBotApp()
  const isPaused = Boolean(
    bot.paused_by_hand || localDesk?.paused || (feed?.source === 'local' && feed?.status?.paused)
  )
  const liveStatus = feed?.source === 'local' ? feed.status : localDesk
  const liveActivity = (() => {
    const plan = liveStatus?.post_plan ?? []
    const nowMs = Date.now()
    const nextSlots = plan
      .map((p) => (typeof p.next_slot_at === 'string' && p.next_slot_at ? p.next_slot_at : null))
      .filter((s): s is string => s !== null)
      .sort()
    if (nextSlots.length > 0) {
      const slotText = fmtSlot(nextSlots[0], nowMs)
      return slotText ? `next post ${slotText}` : 'posting scheduled'
    }
    const ready = liveStatus?.clips?.ready
    if (typeof ready === 'number' && ready > 0) return `${ready} ${ready === 1 ? 'clip' : 'clips'} queued`
    const activeCamps = (liveStatus?.campaigns ?? []).filter((c) => c.status === 'joined' || c.status === 'works').length
    if (activeCamps > 0) return `${activeCamps} active ${activeCamps === 1 ? 'campaign' : 'campaigns'}`
    return null
  })()
  if (!bot.running || isPaused || !liveActivity) return null
  return (
    <span className="acc-bot-activity" title={liveActivity}>
      · {liveActivity}
    </span>
  )
}
