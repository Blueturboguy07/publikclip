// CHAT-7 to CHAT-9: the only place the chat writes anything, and only from a tap.
import { api, bot } from '../api'
import { isManualJoinSource, sourceName } from '../desk/campaigns'
import type { CampaignRow } from '../desk/campaigns'
import { isPastedSource } from '../desk/pastedCampaign'
import { accountName } from '../desk/accounts'
import { findAccount, findCampaigns } from './data'
import type { ChatData } from './data'
import type { ActionKind, ActionState, Block } from './types'
import type { IconName } from '../desk/ui'

export interface Deps {
  clipCampaign: (campaignId: string, captions?: string) => Promise<Reply>
  addCampaign: () => void
  connectAccount: () => void
  connectAi: () => void
  changed: () => void
}

export interface Offer {
  key: string
  kind: ActionKind
  label: string
  icon: IconName
  main: boolean
  /** writes leave a record on the card; opening a sheet does not */
  writes: boolean
  /** other keys this same write may have been recorded under */
  aliases?: string[]
  /** the account this write targets, when it posts or queues a clip */
  account?: string
  run: () => Promise<ActionState>
}

const done = (note: string): ActionState => ({ status: 'done', note })
const failed = (note: string): ActionState => ({ status: 'failed', note })

/** what already stands in the way of this button, if anything does */
export function actionFor(offer: Offer, actions: Record<string, ActionState>): ActionState | undefined {
  return [offer.key, ...(offer.aliases ?? [])].map((k) => actions[k]).find((a) => a && a.status !== 'failed')
}

type Reply = { ok: boolean; error?: string; message?: string; code?: string; outcome?: string; reason?: string | null }

/** CHAT-9: the call went out and nobody knows what became of it */
export const noAnswer = (r: Reply) => r.outcome === 'unknown' || ['timeout', 'bot_timeout', 'bot_broken'].includes(r.code ?? '')

const unsure = (why: string | null | undefined): ActionState => ({ status: 'unknown', note: `${why ? `${why.replace(/[.\s]+$/, '')}. ` : ''}The result is not known. It will not be sent again from here.` })

/** a campaign goes by several ids, and which one names its row depends on what has been read */
export const campaignIds = (row: CampaignRow) => [...new Set([row.id, row.botId, row.marketId, row.app?.id].filter((x): x is string => Boolean(x)))]

/** `costs`: the write publishes or spends AI credit, so an unanswered one locks (CHAT-9) */
async function write(call: () => Promise<Reply>, good: string, deps: Deps, costs = false): Promise<ActionState> {
  try {
    const r = await call()
    if (costs && noAnswer(r)) return unsure(r.reason || r.message || r.error)
    if (!r.ok) return failed(r.message || r.error || 'That did not work.')
    deps.changed()
    return done(good)
  } catch (err) {
    const why = err instanceof Error ? err.message : String(err)
    return costs ? unsure(why) : failed(why)
  }
}

export function campaignOffers(row: CampaignRow, data: ChatData, deps: Deps): Offer[] {
  const out: Offer[] = []
  if (row.standing === 'closed') return out
  const pasted = isPastedSource(row.source)
  const manualJoin = pasted ? row.joined === false : row.standing === 'open' && isManualJoinSource(row.source)
  if (manualJoin) {
    out.push({ key: `join:${row.id}`, kind: 'join', label: 'I joined this', icon: 'check', main: true, writes: true, run: () => write(() => bot.campaignJoined(row.id), 'Marked as joined.', deps) })
  }
  const app = pasted ? null : row.app
  if (app && app.source_footage_urls.length > 0) {
    out.push({
      key: `make_clips:${row.id}`, kind: 'make_clips', label: 'Make clips, uses AI credit', icon: 'cut', main: !manualJoin, writes: true,
      run: () => write(() => deps.clipCampaign(app.id, app.recommended_preset), 'Clipping started. It runs in Studio.', deps, true)
    })
  }
  if (!pasted || row.unfairRules) {
    if (row.standing === 'skipped') {
      if (!row.marketplaceOff) {
        out.push({ key: `work:${row.id}`, kind: 'work', label: row.unfairRules ? 'Work anyway' : 'Work on it', icon: 'check', main: false, writes: true, run: () => write(() => bot.setCampaign(row.id, 'work'), `The bot now works on ${row.title}.`, deps) })
      }
    } else if (data.status) {
      out.push({ key: `skip:${row.id}`, kind: 'skip', label: 'Skip it', icon: 'close', main: false, writes: true, run: () => write(() => bot.setCampaign(row.id, 'skip'), `The bot now skips ${row.title}.`, deps) })
    }
  }
  return out.map((o) => ({ ...o, aliases: campaignIds(row).map((id) => `${o.kind}:${id}`) }))
}

const unposted = (handle: string, why: string | null | undefined): ActionState => ({
  status: 'unknown',
  note: `${why ? `${why.replace(/[.\s]+$/, '')}. ` : ''}Unknown whether it posted to ${handle}. It will not be sent again from here.`
})

/** A ready bot clip can be posted; a clip made in this app can be queued. */
export function clipOffers(clipId: string, data: ChatData, deps: Deps, wanted?: string): Offer[] {
  const post = data.posts.find((p) => p.clipId === clipId || p.id === clipId)
  const storedReady = data.status?.stored_clips?.find((c) => c.clip_id === clipId && c.state === 'ready')
  if (!post && !storedReady) return []
  const ready =
    post?.state === 'ready' && post.clipId
      ? { id: post.clipId, platform: post.platform, account: post.account }
      : storedReady?.clip_id
        ? { id: storedReady.clip_id, platform: (storedReady.platform ?? '').toLowerCase(), account: storedReady.account ?? '' }
        : null
  const platform = ready ? ready.platform : post?.platform ?? ''
  const clipAccount = ready ? ready.account : post?.account ?? ''
  const chosen = wanted ? findAccount(wanted, data) : null
  if (wanted && !chosen) return []
  const connected = data.accounts.filter((a) => a.state === 'connected' && (!platform || a.platform === platform))
  const targets = connected.filter((a) => (chosen ? a.id === chosen : clipAccount ? a.id === clipAccount || a.handle.replace(/^@/, '') === accountName(clipAccount, data.status).replace(/^@/, '') : true))
  if (ready) {
    const id = ready.id
    return targets.slice(0, 3).map((a) => ({
      key: `post_now:${id}`, kind: 'post_now' as const, label: `Post publicly to ${a.handle}`, icon: 'send' as const, main: true, writes: true, account: a.id,
      run: async (): Promise<ActionState> => {
        try {
          const r = await bot.postNow(id, a.id)
          const outcome = noAnswer(r) ? 'unknown' : r.outcome ?? (r.ok ? (r.url ? 'posted' : 'unknown') : 'not_posted')
          if (outcome !== 'not_posted') deps.changed()
          if (outcome === 'posted') return done(`Posted to ${a.handle}.`)
          if (outcome === 'unknown') return unposted(a.handle, r.reason || (r.ok ? null : r.error))
          return failed(r.reason || (r.ok ? 'It was not posted.' : r.error))
        } catch (err) {
          return unposted(a.handle, err instanceof Error ? err.message : String(err))
        }
      }
    }))
  }
  if (post && post.state === 'made' && post.job) {
    const job = post.job
    return (chosen ? targets : connected).slice(0, 3).map((a) => ({
      key: `queue:${post.id}`, kind: 'queue' as const, label: `Queue for ${a.handle}`, icon: 'send' as const, main: true, writes: true, account: a.id,
      run: () =>
        write(async () => {
          // nothing has been sent yet, so a failure to look the file up is a plain refusal
          const results = await api.jobResults(job.id).catch(() => null)
          const file = results?.render?.outputs?.find((o) => o.clip === job.clip)?.path
          if (!file) return { ok: false, error: 'The rendered file is not on this computer.' }
          return bot.clipQueue(file, a.id, { campaign: post.campaignKey ?? undefined, title: post.title ?? undefined })
        }, `Queued for ${a.handle}. The bot posts it publicly at its next slot.`, deps, true)
    }))
  }
  return []
}

/** CHAT-8: the buttons the model may ask for, only where the data says they apply. */
export function offersFor(block: Extract<Block, { type: 'action' }>, data: ChatData, deps: Deps): Offer[] {
  const open = (kind: ActionKind, label: string, icon: IconName, go: () => void): Offer[] => [
    { key: kind, kind, label, icon, main: true, writes: false, run: async () => (go(), done('')) }
  ]
  if (block.action === 'add_campaign') return open('add_campaign', 'Add a campaign', 'link', deps.addCampaign)
  if (block.action === 'connect_account') return open('connect_account', 'Connect account', 'plug', deps.connectAccount)
  if (block.action === 'connect_ai') return open('connect_ai', 'Connect AI', 'settings', deps.connectAi)
  if (block.action === 'queue' || block.action === 'post_now') {
    return block.clip ? clipOffers(block.clip, data, deps, block.account).filter((o) => o.kind === block.action) : []
  }
  const found = block.campaign ? findCampaigns(block.campaign, data) : []
  return found.length === 1 ? campaignOffers(found[0], data, deps).filter((o) => o.kind === block.action) : []
}

export const offerName = (row: CampaignRow) => `${row.title} (${sourceName(row.source)})`
