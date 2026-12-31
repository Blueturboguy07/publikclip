// CHAT-7: what became of a tap whose result nobody saw, read from the real data. Only proof that the write
// happened settles it. Anything else leaves the button locked, so a second write can never follow.
import type { JobSummary } from '../types'
import type { ChatData } from './data'
import type { ActionKind, ActionState } from './types'

export interface Evidence {
  /** the line to show when the data proves the write happened */
  done?: string
  /** what the data does say, when it proves nothing */
  known?: string
}

const NOT_ONLINE = ['posting', 'unconfirmed', 'lost', 'unknown', 'failed', 'ready', 'waiting', 'held', 'blocked', 'made']

export function evidenceOf(key: string, action: Pick<ActionState, 'at' | 'account'>, data: ChatData, jobs: JobSummary[]): Evidence {
  const { at, account } = action
  const cut = key.indexOf(':')
  const kind = key.slice(0, cut) as ActionKind
  const subject = key.slice(cut + 1)

  if (kind === 'post_now') {
    const rows = data.posts.filter((p) => p.clipId === subject && (!account || p.account === account))
    const stored = (data.status?.stored_clips ?? []).filter((c) => c.clip_id === subject && (!account || !c.account || c.account === account))
    // post times are whole seconds
    if (at !== undefined && rows.some((p) => p.url && !NOT_ONLINE.includes(p.state) && Date.parse(p.postedAt ?? '') >= at - 1000)) {
      return { done: 'The bot shows this clip as posted.' }
    }
    if (rows.some((p) => p.state === 'posting') || stored.some((c) => c.state === 'posting')) return { known: 'The bot shows it as being posted.' }
    if (rows.some((p) => p.state === 'ready' || p.state === 'waiting') || stored.some((c) => c.state === 'ready')) {
      return { known: 'The bot still lists it as ready and shows no post of it.' }
    }
    return { known: 'The bot shows no post of it.' }
  }
  if (kind === 'queue') {
    const queued = data.posts.some(
      (p) => p.clipId && p.job && `made:${p.job.id}:${p.job.clip}` === subject && (!account || p.account === account) && p.state !== 'made' && p.state !== 'failed'
    )
    return queued ? { done: 'The bot has this clip.' } : { known: 'The bot does not list it in its queue.' }
  }

  const row = data.rows.find((r) => [r.id, r.botId, r.marketId, r.app?.id].includes(subject))
  if (!row) return { known: 'The campaign is not in the list that was read.' }
  if (kind === 'join') return row.joined === true ? { done: 'The campaign shows as joined.' } : { known: 'The campaign does not show as joined.' }
  if (kind === 'work' || kind === 'skip') {
    const listed = data.status?.campaigns?.some((c) => c.key === row.id || c.id === row.botId)
    if (!listed) return { known: 'The bot has not been read for this campaign.' }
    if (kind === 'skip') return row.standing === 'skipped' ? { done: 'The bot leaves this campaign out.' } : { known: 'The bot does not leave it out.' }
    return row.standing !== 'skipped' && row.standing !== 'closed' ? { done: 'The bot no longer leaves this campaign out.' } : { known: 'The bot still leaves it out.' }
  }
  if (kind === 'make_clips') {
    const footage = row.app?.source_footage_urls ?? []
    // job times are whole seconds
    const started = at !== undefined && jobs.some((j) => j.source && footage.includes(j.source) && Date.parse(j.started_at ?? '') >= at - 1000)
    return started ? { done: 'A clipping job for its footage is in Studio.' } : { known: 'No clipping job from this tap is listed.' }
  }
  return {}
}
