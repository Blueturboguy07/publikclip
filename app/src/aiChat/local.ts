// CHAT-12: with no AI engine the usual requests are still answered from the data.
import type { CampaignRow } from '../desk/campaigns'
import { campaignByIdIn, campaignsIn, findCampaigns, isLink } from './data'
import type { ChatData } from './data'
import type { Block } from './types'

export interface LocalAnswer {
  text: string
  blocks: Block[]
}

export const STARTERS = [
  { label: "What's earning?", say: 'What is earning?' },
  { label: 'Run a campaign', say: 'Show me campaigns I can run' },
  { label: 'Account health', say: 'How are my accounts?' },
  { label: 'Views this week', say: 'Show views for the last 7 days' }
]

const TOPIC_WORD = /^(?:my\s+)?(?:campaigns?|clips?|posts?|views?|accounts?|health|money|earnings?|overview|status)$/i
const QUERY_RE =
  /^\s*(?:run|check|open|show(?:\s+me)?|tell\s+me\s+about|what(?:'s|\s+is)?\s+about|how(?:'s|\s+is)?|about|info\s+(?:on|about)|details\s+(?:on|for|about)|look\s+up|find)\s+(?:the\s+)?(.+?)(?:\s+campaign)?[\s?.!]*$/i

const campaignAnswer = (query: string, found: CampaignRow[]): LocalAnswer =>
  found.length === 1
    ? { text: 'Here is what the bot has on it.', blocks: [{ type: 'campaign', campaign: found[0].id }] }
    : { text: 'Several campaigns match.', blocks: [{ type: 'campaign', campaign: query }] }

export function localAnswer(message: string, data: ChatData): LocalAnswer | null {
  const link = message.match(/https?:\/\/\S+/i)?.[0]?.replace(/[.,!?;:)\]]+$/, '')
  const m = message.toLowerCase()
  const has = (re: RegExp) => re.test(m)
  if (link && isLink(link)) {
    const found = findCampaigns(link, data)
    return found.length
      ? campaignAnswer(link, found)
      : { text: 'The bot has not seen this link, so it has no score or terms for it. Add it first.', blocks: [{ type: 'action', action: 'add_campaign' }] }
  }
  const byId = campaignByIdIn(message, data)
  if (byId) return campaignAnswer(byId.id, [byId])
  const named = campaignsIn(message, data)
  if (named.length) return campaignAnswer(named[0].title, named)
  const asked = message.match(QUERY_RE)
  if (asked) {
    const q = asked[1].trim()
    if (q && !TOPIC_WORD.test(q)) {
      const found = findCampaigns(q, data)
      if (found.length) return campaignAnswer(q, found)
    }
  }
  if (has(/campaign/)) return { text: 'These are the campaigns the bot knows.', blocks: [{ type: 'campaign_list', filter: has(/joined|working|mine|my /) ? 'joined' : 'all' }] }
  if (has(/earn|money|paid|pay|revenue|\$/)) return { text: 'This is the money so far.', blocks: [{ type: 'money' }] }
  if (has(/account|health|shadow|ban|reach/)) return { text: 'This is how your accounts are doing.', blocks: [{ type: 'health' }] }
  if (has(/view/)) return { text: 'Views of the posts made on each day.', blocks: [{ type: 'views', days: has(/30|month/) ? 30 : has(/14|two weeks/) ? 14 : 7 }] }
  if (has(/clip|post/)) return { text: 'Here are your clips.', blocks: [{ type: 'clips', state: has(/ready|queue/) ? 'ready' : has(/held|hold/) ? 'held' : 'posted' }] }
  if (has(/need|todo|to do|today|overview|status|happen|what'?s up/)) return { text: 'Here is today.', blocks: [{ type: 'overview' }] }
  const fallback = findCampaigns(message, data)
  if (fallback.length) return campaignAnswer(message.trim(), fallback)
  return null
}
