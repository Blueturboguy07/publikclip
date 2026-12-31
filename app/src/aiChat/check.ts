// CHAT-5: nothing the model sends is drawn before it passes here. A block holds references only.
import { ACTIONS } from './types'
import type { ActionKind, Block, CampaignFilter, ClipFilter, StepState } from './types'

export const MAX_BLOCKS = 6
export const REFUSED = 'A part of this answer could not be shown.'

export const plain = (v: unknown, max = 200): string =>
  typeof v === 'string'
    ? v
        // control and direction-override characters
        .replace(/[\u0000-\u0008\u000b-\u001f\u007f\u200b-\u200f\u202a-\u202e\u2066-\u2069]/g, ' ')
        .replace(/\u2014/g, ', ')
        .trim()
        .slice(0, max)
    : ''

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v)

/** an optional reference: undefined when absent, null when it has the wrong type */
const ref = (v: unknown): string | undefined | null =>
  v === undefined || v === null || v === '' ? undefined : typeof v === 'string' && v.length <= 300 ? v : null

const oneOf = <T,>(v: unknown, list: readonly T[]): T | undefined | null =>
  v === undefined || v === null ? undefined : list.includes(v as T) ? (v as T) : null

const only = (o: Block): Block => Object.fromEntries(Object.entries(o).filter(([, v]) => v !== undefined)) as Block

function parse(b: Record<string, unknown>): Block | null {
  const campaign = ref(b.campaign)
  const account = ref(b.account)
  const clip = ref(b.clip)
  if (campaign === null || account === null || clip === null) return null
  switch (b.type) {
    case 'text': {
      const text = plain(b.text, 2000)
      return text ? { type: 'text', text } : null
    }
    case 'overview':
    case 'money':
      return { type: b.type }
    case 'health':
      return only({ type: 'health', account })
    case 'campaign':
      return campaign ? { type: 'campaign', campaign } : null
    case 'campaign_list': {
      const filter = oneOf<CampaignFilter>(b.filter, ['joined', 'open', 'all'])
      return filter === null ? null : only({ type: 'campaign_list', filter })
    }
    case 'compare': {
      const list = b.campaigns
      if (!Array.isArray(list) || list.length < 2 || list.length > 4) return null
      const ids = list.map(ref)
      return ids.every((x): x is string => typeof x === 'string') ? { type: 'compare', campaigns: ids } : null
    }
    case 'clips': {
      const state = oneOf<ClipFilter>(b.state, ['ready', 'posted', 'held', 'made'])
      return state === null ? null : only({ type: 'clips', campaign, account, state })
    }
    case 'views': {
      const days = oneOf<7 | 14 | 30>(b.days, [7, 14, 30])
      return days === null ? null : only({ type: 'views', account, days })
    }
    case 'steps': {
      const items = b.items
      if (!Array.isArray(items) || items.length < 1 || items.length > 8) return null
      const out = items.map((x) => {
        if (!isObj(x)) return null
        const label = plain(x.label, 80)
        const state = oneOf<StepState>(x.state, ['done', 'now', 'todo', 'blocked'])
        return label && state ? { label, state } : null
      })
      return out.every((x): x is { label: string; state: StepState } => x !== null) ? { type: 'steps', items: out } : null
    }
    case 'choices': {
      const options = b.options
      if (!Array.isArray(options) || options.length < 1 || options.length > 4) return null
      const out = options.map((x) => {
        if (!isObj(x)) return null
        const label = plain(x.label, 40)
        const say = plain(x.say, 200)
        return label && say ? { label, say } : null
      })
      return out.every((x): x is { label: string; say: string } => x !== null) ? { type: 'choices', options: out } : null
    }
    case 'action': {
      const action = oneOf<ActionKind>(b.action, ACTIONS)
      return action ? only({ type: 'action', action, campaign, clip, account }) : null
    }
    default:
      return null
  }
}

/** Never throws. What is refused becomes its own words as plain text, or one line saying so. */
export function checkBlock(b: unknown): Block {
  if (!isObj(b)) return { type: 'text', text: plain(b, 2000) || REFUSED }
  return parse(b) ?? { type: 'text', text: plain(b.text, 2000) || REFUSED }
}

export function checkBlocks(list: unknown): Block[] {
  if (!Array.isArray(list)) return []
  const out = list.slice(0, MAX_BLOCKS).map(checkBlock)
  // one line about refused parts is enough
  return out.filter((b, i) => !(b.type === 'text' && b.text === REFUSED && out.findIndex((x) => x.type === 'text' && x.text === REFUSED) !== i))
}
