import type { AiEngine, AppealMode, BotPlatform, MarketplaceName } from '../types'
import type { GuidedStage, LiveSetupState } from './types'

export interface GuidedTurnResult {
  reply: string
  toolCalls: { name: string; args: Record<string, unknown> }[]
  quickReplies: string[]
  nextStage: GuidedStage
  done: boolean
}

const SITE_RE = /(?:https?:\/\/)?(?:www\.)?([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:com|io|co|net|org|app|ai|gg|tv|dev|me|shop|store|xyz)(?:\/[^\s,;]*)?)/i
const HANDLE_RE = /(^|\s)@([A-Za-z0-9._-]{2,40})\b/
const PER_DAY_RE = /\b(\d{1,2})\s*(?:a\s+day|per\s+day|\/\s*day|clips?\s*(?:a|per)?\s*day|daily)\b/i

function extractTopicsFromText(lower: string): string[] {
  const found: string[] = []
  const map: [RegExp, string][] = [
    [/\b(?:gaming|games?|esports|twitch|valorant|fortnite|minecraft|stream(?:er|ing)?)\b/i, 'gaming'],
    [/\b(?:sports?|nba|nfl|ufc|soccer|football|basketball|fitness|gym)\b/i, 'sports'],
    [/\b(?:music|podcasts?|hip[\s-]?hop|beats?|songs?)\b/i, 'music'],
    [/\b(?:tech|ai|coding|software|saas|startup|business)\b/i, 'tech'],
    [/\b(?:comedy|memes?|funny|clips?)\b/i, 'comedy']
  ]
  for (const [re, label] of map) {
    if (re.test(lower) && !found.includes(label)) {
      found.push(label)
    }
  }
  return found
}

function extractPlatformsFromText(lower: string): BotPlatform[] {
  const out: BotPlatform[] = []
  if (/\b(?:youtube|yt|shorts)\b/.test(lower)) out.push('youtube')
  if (/\b(?:tiktok|tt)\b/.test(lower)) out.push('tiktok')
  if (/\b(?:instagram|insta|ig|reels)\b/.test(lower)) out.push('instagram')
  return out
}

function extractMarketplacesFromText(lower: string): MarketplaceName[] {
  const out: MarketplaceName[] = []
  if (/\bvyro\b/.test(lower)) out.push('vyro')
  if (/\bclipster\b/.test(lower)) out.push('clipster')
  if (/\bcontent\s*rewards?\b/.test(lower)) out.push('contentrewards')
  return out
}

export function nextGuidedPrompt(stage: GuidedStage, state: LiveSetupState): { reply: string; quickReplies: string[]; stage: GuidedStage } {
  switch (stage) {
    case 'ai':
      return {
        stage: 'ai',
        reply: 'Which AI engine should PublikClip use? Publik API is recommended because it works out of the box.',
        quickReplies: ['Use Publik API', 'Use Claude Code', 'Use Gemini key', 'Use Local Ollama']
      }
    case 'business':
      return {
        stage: 'business',
        reply: 'Share your website or main social handle so PublikClip learns your brand, or skip for now.',
        quickReplies: ['Skip business context', 'Connect YouTube', 'Connect TikTok']
      }
    case 'accounts': {
      const count = state.accounts.length
      return {
        stage: 'accounts',
        reply:
          count > 0
            ? `You have ${count} account${count === 1 ? '' : 's'} connected. Connect another platform or move to clipping platforms.`
            : 'Which social account do you want to connect first? A browser window will open so you can sign in directly.',
        quickReplies: ['Connect YouTube', 'Connect TikTok', 'Connect Instagram', 'Next: clipping platforms']
      }
    }
    case 'platforms':
      return {
        stage: 'platforms',
        reply: 'Do you want to link a clipping platform like Vyro, Clipster, or Content Rewards?',
        quickReplies: ['Connect Vyro', 'Connect Clipster', 'Connect Content Rewards', 'Next: topics']
      }
    case 'topics':
      return {
        stage: 'topics',
        reply: 'What topics should your clips focus on? Pick one or type your own.',
        quickReplies: ['Gaming', 'Sports', 'Music and podcasts', 'General']
      }
    case 'limits':
      return {
        stage: 'limits',
        reply: 'How many clips per day should each account post?',
        quickReplies: ['1 a day', '2 a day', 'Keep default limits']
      }
    case 'appeals':
      return {
        stage: 'appeals',
        reply: 'How should PublikClip handle copyright or moderation appeals?',
        quickReplies: ['Ask me first', 'Handle automatically', 'Turn appeals off']
      }
    case 'launch': {
      const hasAccounts = state.accounts.length > 0
      const quick: string[] = []
      if (hasAccounts && !state.accounts.some((a) => a.posting)) {
        quick.push('Turn posting on')
      }
      if (!state.botRunning) {
        quick.push('Start the bot')
      }
      quick.push('Finish setup')
      return {
        stage: 'launch',
        reply: 'Almost done. Would you like to turn posting on or start the bot now? I will ask you to click Confirm before either happens.',
        quickReplies: quick
      }
    }
    case 'summary':
    case 'welcome':
    default:
      return {
        stage: 'business',
        reply: 'Tell me what you want to set up, or pick a quick option below.',
        quickReplies: ['Connect YouTube', 'Connect TikTok', 'Gaming clips, 2 a day', 'Use Publik API']
      }
  }
}

/**
 * Deterministic zero-model guided setup turn (CH6).
 * Handles both free-form messages ("gaming clips on YouTube, 3 a day, mysite.com")
 * and 1-click quick replies so setup works smoothly even without any model call.
 */
export function runGuidedTurn(
  userText: string,
  stage: GuidedStage,
  state: LiveSetupState
): GuidedTurnResult {
  const text = userText.trim()
  const lower = text.toLowerCase()
  const toolCalls: { name: string; args: Record<string, unknown> }[] = []

  // Explicit finish
  if (/^(?:finish|done|finish setup|all done|that's all|thats all)$/i.test(text)) {
    return {
      reply: 'Setup is wrapped up. Here is a summary of your live settings and what happens next.',
      toolCalls: [],
      quickReplies: ['Start the bot', 'Connect another account'],
      nextStage: 'summary',
      done: true
    }
  }

  // Explicit engine choice
  let engineChosen: AiEngine | null = null
  if (/\b(?:use\s+)?publik(?:\s+api)?\b/.test(lower)) engineChosen = 'publik'
  else if (/\b(?:use\s+)?claude(?:\s+code)?\b/.test(lower)) engineChosen = 'claude'
  else if (/\b(?:use\s+)?gemini\b/.test(lower)) engineChosen = 'gemini'
  else if (/\b(?:use\s+)?ollama\b/.test(lower)) engineChosen = 'ollama'
  if (engineChosen && (stage === 'ai' || /\b(?:use|switch|choose|pick)\b/.test(lower))) {
    toolCalls.push({ name: 'set_ai_engine', args: { engine: engineChosen } })
  }

  // Explicit start/stop bot
  if (/\bstart(?:\s+the)?\s+bot\b/.test(lower)) {
    toolCalls.push({ name: 'start_bot', args: {} })
  } else if (/\bstop(?:\s+the)?\s+bot\b/.test(lower)) {
    toolCalls.push({ name: 'stop_bot', args: {} })
  }

  // Explicit turn posting on / off
  if (/\bturn\s+posting\s+on\b|\benable\s+posting\b/.test(lower)) {
    const target = state.accounts.find((a) => !a.posting) || state.accounts[0]
    if (target) {
      toolCalls.push({ name: 'enable_posting', args: { account_id: target.id, posting: true } })
    } else {
      return {
        reply: 'Connect at least one social account first, then we can turn posting on.',
        toolCalls: [],
        quickReplies: ['Connect YouTube', 'Connect TikTok', 'Connect Instagram'],
        nextStage: 'accounts',
        done: false
      }
    }
  }

  // Website or handle in free-form message
  const siteMatch = text.match(SITE_RE)
  const handleMatch = text.match(HANDLE_RE)
  if (siteMatch && !/\bskip\b/.test(lower)) {
    const url = siteMatch[0].startsWith('http') ? siteMatch[0] : `https://${siteMatch[0]}`
    toolCalls.push({ name: 'read_business_context', args: { source: url } })
  } else if (handleMatch && (stage === 'business' || /\b(?:handle|profile|site|brand|account)\b/.test(lower))) {
    toolCalls.push({ name: 'read_business_context', args: { source: `@${handleMatch[2]}` } })
  }

  // Daily limit in free-form message or limits stage
  const perDayMatch = text.match(PER_DAY_RE)
  if (perDayMatch) {
    const raw = Number(perDayMatch[1])
    if (raw >= 1) {
      toolCalls.push({ name: 'set_limits', args: { paid_per_day: Math.min(2, raw) } })
    }
  } else if (stage === 'limits' && /^\d{1,2}$/.test(text)) {
    const raw = Number(text)
    if (raw >= 1) {
      toolCalls.push({ name: 'set_limits', args: { paid_per_day: Math.min(2, raw) } })
    }
  }

  // Appeals mode
  let appealMode: AppealMode | null = null
  if (stage === 'appeals' || /\bappeals?\b/.test(lower)) {
    if (/\b(?:auto|automatic|automatically)\b/.test(lower)) appealMode = 'auto'
    else if (/\b(?:ask|ask me)\b/.test(lower)) appealMode = 'ask'
    else if (/\b(?:off|disable|no appeals|turn appeals off)\b/.test(lower)) appealMode = 'off'
  }
  if (appealMode) {
    toolCalls.push({ name: 'set_appeals_mode', args: { mode: appealMode } })
  }

  // Topics
  const detectedTopics = extractTopicsFromText(lower)
  if (detectedTopics.length > 0 && !/\bconnect\b/.test(lower)) {
    toolCalls.push({ name: 'set_topics', args: { topics: detectedTopics } })
  } else if (stage === 'topics' && !/\b(?:skip|next)\b/.test(lower) && text.length >= 2 && text.length <= 120) {
    const parts = text
      .split(/,|and/i)
      .map((p) => p.trim())
      .filter((p) => p.length >= 2 && p.length <= 60)
    if (parts.length > 0) {
      toolCalls.push({ name: 'set_topics', args: { topics: parts.slice(0, 6) } })
    }
  }

  // Clipping platforms
  const mks = extractMarketplacesFromText(lower)
  for (const mk of mks) {
    const link = /\blink\b/.test(lower)
    toolCalls.push({ name: 'connect_platform', args: { marketplace: mk, link_accounts: link } })
  }

  // Social accounts (connect one at a time so browser windows don't collide)
  const plats = extractPlatformsFromText(lower)
  if (plats.length > 0 && (stage === 'accounts' || stage === 'welcome' || /\b(?:connect|add|sign\s*in|post|on\s+my)\b/.test(lower))) {
    const already = new Set(state.accounts.map((a) => a.platform))
    const nextPlat = plats.find((p) => !already.has(p)) || plats[0]
    if (nextPlat) {
      toolCalls.push({ name: 'connect_account', args: { platform: nextPlat } })
    }
  }

  // Decide next stage smoothly
  let nextStage: GuidedStage = stage
  if (/\bnext:\s*clipping\s+platforms\b/i.test(lower)) nextStage = 'platforms'
  else if (/\bnext:\s*topics\b/i.test(lower)) nextStage = 'topics'
  else if (/\bskip\s+business\b/i.test(lower)) nextStage = 'accounts'
  else if (/\bkeep\s+default\s+limits\b/i.test(lower)) nextStage = 'appeals'
  else if (stage === 'welcome') {
    nextStage = toolCalls.some((c) => c.name === 'connect_account') ? 'accounts' : state.accounts.length === 0 ? 'accounts' : 'platforms'
  } else if (stage === 'ai') nextStage = 'business'
  else if (stage === 'business') nextStage = 'accounts'
  else if (stage === 'accounts' && /\b(?:skip|next|done)\b/.test(lower)) nextStage = 'platforms'
  else if (stage === 'platforms' && (/\b(?:skip|next|done)\b/.test(lower) || mks.length > 0)) nextStage = 'topics'
  else if (stage === 'topics' && (/\b(?:skip|next|done)\b/.test(lower) || toolCalls.some((c) => c.name === 'set_topics'))) nextStage = 'limits'
  else if (stage === 'limits' && (/\b(?:skip|next|done)\b/.test(lower) || toolCalls.some((c) => c.name === 'set_limits'))) nextStage = 'appeals'
  else if (stage === 'appeals' && (/\b(?:skip|next|done)\b/.test(lower) || appealMode !== null)) nextStage = 'launch'
  else if (stage === 'launch' && toolCalls.some((c) => c.name === 'start_bot')) nextStage = 'summary'

  const prompt = nextGuidedPrompt(nextStage, state)
  if (toolCalls.length > 0) {
    return {
      reply: `Got it. Running ${toolCalls.length === 1 ? 'that step' : `${toolCalls.length} setup steps`} now.`,
      toolCalls,
      quickReplies: prompt.quickReplies,
      nextStage: prompt.stage,
      done: false
    }
  }

  return {
    reply: prompt.reply,
    toolCalls: [],
    quickReplies: prompt.quickReplies,
    nextStage: prompt.stage,
    done: false
  }
}
