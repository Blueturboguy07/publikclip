import { classifyBusinessInput, SOCIAL_MAX_PRICE_TEXT } from '../accounts/businessContext'
import type { AiEngine, AppealMode, BotPlatform, BusinessSocialKind, MarketplaceName, ProfitProfile } from '../types'
import type {
  ChatToolName,
  ConfirmationSpec,
  LiveSetupState,
  ValidatedToolCall
} from './types'
import { canonicalPayoutSite } from '../desk/payouts'
import { wrapUntrustedData } from './untrusted'

export interface ToolSpec {
  name: ChatToolName
  description: string
  mutates: boolean
  confirm_required: boolean | 'conditional'
  params: Record<string, string>
}

/** Finite allowlist of tools the chat setup agent may call (CH2). */
export const CHAT_TOOLS: readonly ToolSpec[] = [
  {
    name: 'get_state',
    description: 'Read live setup state for AI, site context, accounts, platforms, topics, limits, appeals, and bot.',
    mutates: false,
    confirm_required: false,
    params: {}
  },
  {
    name: 'set_ai_engine',
    description: 'Select the AI engine: publik (recommended default), claude, gemini, or ollama.',
    mutates: true,
    confirm_required: false,
    params: { engine: 'publik | claude | gemini | ollama' }
  },
  {
    name: 'read_business_context',
    description: 'Read business context from a website URL, YouTube channel, or Instagram/TikTok handle.',
    mutates: true,
    confirm_required: 'conditional',
    params: { source: 'website URL or @handle', platform: 'optional: instagram | tiktok | youtube' }
  },
  {
    name: 'connect_account',
    description: 'Open the browser sign-in window to connect a YouTube, Instagram, or TikTok account.',
    mutates: true,
    confirm_required: false,
    params: { platform: 'youtube | instagram | tiktok', account_id: 'optional existing account id to reconnect' }
  },
  {
    name: 'check_account',
    description: 'Verify whether a connected account sign-in session is active.',
    mutates: false,
    confirm_required: false,
    params: { account_id: 'account id' }
  },
  {
    name: 'enable_posting',
    description: 'Turn automatic posting on or off for a connected account. Turning on requires user click confirmation.',
    mutates: true,
    confirm_required: 'conditional',
    params: { account_id: 'account id', posting: 'boolean' }
  },
  {
    name: 'remove_account',
    description: 'Remove an account from PublikClip. Always requires user click confirmation.',
    mutates: true,
    confirm_required: true,
    params: { account_id: 'account id', purge: 'optional boolean' }
  },
  {
    name: 'connect_platform',
    description: 'Open sign-in or account linking for a clipping platform (clipster, vyro, clipping, tryshoot, contentrewards).',
    mutates: true,
    confirm_required: false,
    params: { marketplace: 'clipster | vyro | clipping | tryshoot | contentrewards', link_accounts: 'optional boolean' }
  },
  {
    name: 'set_platform_clips',
    description: 'Turn new clips on or off for a clipping platform.',
    mutates: true,
    confirm_required: false,
    params: { marketplace: 'clipster | vyro | clipping | tryshoot | contentrewards', new_clips: 'boolean' }
  },
  {
    name: 'set_topics',
    description: 'Save preferred clip topics and account niche lanes (for example gaming, sports, music, general).',
    mutates: true,
    confirm_required: false,
    params: { topics: 'array of 1 to 12 topic strings', account_id: 'optional account id' }
  },
  {
    name: 'list_campaigns',
    description: 'List available clipping campaigns, optionally filtered by platform or search word.',
    mutates: false,
    confirm_required: false,
    params: { source: 'optional: clipster | vyro | clipping | tryshoot | contentrewards', search: 'optional text', scout: 'optional boolean' }
  },
  {
    name: 'set_campaign',
    description: 'Mark a campaign as work or skip.',
    mutates: true,
    confirm_required: false,
    params: { campaign_id: 'campaign id', action: 'work | skip' }
  },
  {
    name: 'set_profit_profile',
    description: 'Set the automatic campaign selection profile.',
    mutates: true,
    confirm_required: false,
    params: { profile: 'max | steady | bold | wins', enabled: 'optional boolean' }
  },
  {
    name: 'set_limits',
    description: 'Set daily posting limit, posting hours (HH:MM-HH:MM), minimum gap in minutes, disk cap GB, or hold new clips.',
    mutates: true,
    confirm_required: false,
    params: {
      paid_per_day: 'optional integer 1..2 (bot daily safety cap)',
      posting_hours: 'optional HH:MM-HH:MM',
      min_gap_minutes: 'optional integer 5..180',
      disk_cap_gb: 'optional integer 1..500',
      hold_new_clips: 'optional boolean'
    }
  },
  {
    name: 'set_appeals_mode',
    description: 'Set how copyright or moderation appeals are handled (auto, ask, off) and optional channel summary.',
    mutates: true,
    confirm_required: false,
    params: { mode: 'auto | ask | off', about: 'optional short text up to 240 chars' }
  },
  {
    name: 'send_appeal',
    description: 'Send a pending appeal to the platform. Always requires user click confirmation.',
    mutates: true,
    confirm_required: true,
    params: { appeal_id: 'appeal id' }
  },
  {
    name: 'start_bot',
    description: 'Start the local posting bot on this computer. Always requires user click confirmation.',
    mutates: true,
    confirm_required: true,
    params: {}
  },
  {
    name: 'stop_bot',
    description: 'Stop the local posting bot on this computer.',
    mutates: true,
    confirm_required: false,
    params: {}
  }
] as const

const TOOL_NAMES = new Set<string>(CHAT_TOOLS.map((t) => t.name))
const ENGINES = new Set<AiEngine>(['publik', 'claude', 'gemini', 'ollama'])
const PLATFORMS = new Set<BotPlatform>(['youtube', 'instagram', 'tiktok'])
const SOCIAL_KINDS = new Set<BusinessSocialKind>(['instagram', 'tiktok', 'youtube'])
const MARKETPLACES = new Set<MarketplaceName>(['clipster', 'vyro', 'clipping', 'tryshoot', 'contentrewards'])
const PRETTY_MARKETPLACES: Record<MarketplaceName, string> = {
  clipster: 'Clipster',
  vyro: 'Vyro',
  clipping: 'CLIPPING',
  tryshoot: 'Try Shoot',
  contentrewards: 'Content Rewards'
}
const PROFILES = new Set<ProfitProfile>(['max', 'steady', 'bold', 'wins'])
const APPEAL_MODES = new Set<AppealMode>(['auto', 'ask', 'off'])

const SAFE_ID_RE = /^[A-Za-z0-9._:-]{1,80}$/
const HOURS_RE = /^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$/
const CTRL_RE = /[\u0000-\u001F\u007F]/
const FORBIDDEN_SCHEME_RE = /^(?:javascript|file|data|vbscript|about|chrome|tauri):/i

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v)
}

function safeString(v: unknown, maxLen: number): string | null {
  if (typeof v !== 'string') return null
  const s = v.trim()
  if (!s || s.length > maxLen || CTRL_RE.test(s)) return null
  return s
}

function safeInt(v: unknown, min: number, max: number): number | null {
  const n = typeof v === 'number' ? v : typeof v === 'string' && /^\d+$/.test(v.trim()) ? Number(v.trim()) : NaN
  if (!Number.isInteger(n) || n < min || n > max) return null
  return n
}

function onlyAllowedKeys(obj: Record<string, unknown>, allowed: string[]): boolean {
  const set = new Set(allowed)
  return Object.keys(obj).every((k) => set.has(k))
}

export function canonicalKey(name: ChatToolName, args: Record<string, unknown>): string {
  const keys = Object.keys(args).sort()
  const sorted: Record<string, unknown> = {}
  for (const k of keys) {
    const val = args[k]
    if (Array.isArray(val)) {
      sorted[k] = val.map((x) => (typeof x === 'string' ? x.trim().toLowerCase() : x))
    } else if (typeof val === 'string') {
      sorted[k] = val.trim().toLowerCase()
    } else {
      sorted[k] = val
    }
  }
  return `${name}:${JSON.stringify(sorted)}`
}

function findAccountLabel(state: LiveSetupState, accountId: string): string {
  const row = state.accounts.find((a) => a.id === accountId)
  if (!row) return accountId
  const h = row.handle ? (row.handle.startsWith('@') ? row.handle : `@${row.handle}`) : row.id
  return `${h} (${row.platform})`
}

export function validateToolCall(
  raw: unknown,
  state: LiveSetupState
): { ok: true; call: ValidatedToolCall } | { ok: false; toolName: string; error: string } {
  if (!isPlainObject(raw)) {
    return { ok: false, toolName: 'invalid_tool', error: 'Blocked a malformed tool request from the AI.' }
  }
  const rawName = typeof raw.name === 'string' ? raw.name.trim() : ''
  if (!rawName || !TOOL_NAMES.has(rawName)) {
    return {
      ok: false,
      toolName: rawName || 'invalid_tool',
      error: `Blocked unsupported tool "${rawName || 'unknown'}". Only built-in setup actions are allowed.`
    }
  }
  const name = rawName as ChatToolName
  const args = raw.args === undefined ? {} : raw.args
  if (!isPlainObject(args)) {
    return { ok: false, toolName: name, error: `Invalid arguments for ${name}.` }
  }

  switch (name) {
    case 'get_state': {
      if (!onlyAllowedKeys(args, [])) {
        return { ok: false, toolName: name, error: 'get_state takes no arguments.' }
      }
      return {
        ok: true,
        call: {
          name,
          args: {},
          label: 'Read live app state',
          mutates: false,
          idempotencyKey: canonicalKey(name, {}),
          confirm: null
        }
      }
    }

    case 'set_ai_engine': {
      if (!onlyAllowedKeys(args, ['engine'])) {
        return { ok: false, toolName: name, error: 'Unexpected argument for set_ai_engine.' }
      }
      const eng = typeof args.engine === 'string' ? args.engine.trim().toLowerCase() : ''
      if (!ENGINES.has(eng as AiEngine)) {
        return { ok: false, toolName: name, error: 'AI engine must be publik, claude, gemini, or ollama.' }
      }
      const clean = { engine: eng as AiEngine }
      const pretty: Record<AiEngine, string> = {
        publik: 'Publik API',
        claude: 'Claude Code',
        gemini: 'Gemini key',
        ollama: 'Local Ollama'
      }
      return {
        ok: true,
        call: {
          name,
          args: clean,
          label: `Use ${pretty[eng as AiEngine]} for AI`,
          mutates: true,
          idempotencyKey: canonicalKey(name, clean),
          confirm: null
        }
      }
    }

    case 'read_business_context': {
      if (!onlyAllowedKeys(args, ['source', 'platform'])) {
        return { ok: false, toolName: name, error: 'Unexpected argument for read_business_context.' }
      }
      const source = safeString(args.source, 240)
      if (!source || FORBIDDEN_SCHEME_RE.test(source) || source.startsWith('/') || source.startsWith('~') || source.includes('..')) {
        return { ok: false, toolName: name, error: 'Business context must be a website address or social @handle.' }
      }
      let platform: BusinessSocialKind | undefined
      if (args.platform !== undefined && args.platform !== null && args.platform !== '') {
        const p = typeof args.platform === 'string' ? args.platform.trim().toLowerCase() : ''
        if (!SOCIAL_KINDS.has(p as BusinessSocialKind)) {
          return { ok: false, toolName: name, error: 'Platform must be instagram, tiktok, or youtube.' }
        }
        platform = p as BusinessSocialKind
      }
      const classified = classifyBusinessInput(source, platform ?? 'instagram')
      if (!classified.kind) {
        return { ok: false, toolName: name, error: 'Could not recognize that website address or handle.' }
      }
      const clean: Record<string, unknown> = platform ? { source, platform } : { source }
      const confirm: ConfirmationSpec | null = classified.paid
        ? {
            kind: 'paid_read_or_spend',
            title: `Read ${classified.label} (${SOCIAL_MAX_PRICE_TEXT})`,
            detail: `Reading recent posts from ${source} via Publik API costs ${SOCIAL_MAX_PRICE_TEXT} (reused for 7 days).`,
            confirmLabel: `Read profile (${SOCIAL_MAX_PRICE_TEXT})`
          }
        : null
      return {
        ok: true,
        call: {
          name,
          args: clean,
          label: `Read business context from ${source}`,
          mutates: true,
          idempotencyKey: canonicalKey(name, clean),
          confirm
        }
      }
    }

    case 'connect_account': {
      if (!onlyAllowedKeys(args, ['platform', 'account_id'])) {
        return { ok: false, toolName: name, error: 'Unexpected argument for connect_account.' }
      }
      const plat = typeof args.platform === 'string' ? args.platform.trim().toLowerCase() : ''
      if (!PLATFORMS.has(plat as BotPlatform)) {
        return { ok: false, toolName: name, error: 'Platform must be youtube, instagram, or tiktok.' }
      }
      let accountId: string | undefined
      if (args.account_id !== undefined && args.account_id !== null && args.account_id !== '') {
        const aid = safeString(args.account_id, 80)
        if (!aid || !SAFE_ID_RE.test(aid)) {
          return { ok: false, toolName: name, error: 'Invalid account id.' }
        }
        accountId = aid
      }
      const clean: Record<string, unknown> = accountId ? { platform: plat, account_id: accountId } : { platform: plat }
      const prettyPlat = plat === 'youtube' ? 'YouTube' : plat === 'instagram' ? 'Instagram' : 'TikTok'
      return {
        ok: true,
        call: {
          name,
          args: clean,
          label: accountId ? `Reconnect ${prettyPlat} account` : `Connect ${prettyPlat} account`,
          mutates: true,
          idempotencyKey: canonicalKey(name, clean),
          confirm: null
        }
      }
    }

    case 'check_account': {
      if (!onlyAllowedKeys(args, ['account_id'])) {
        return { ok: false, toolName: name, error: 'Unexpected argument for check_account.' }
      }
      const aid = safeString(args.account_id, 80)
      if (!aid || !SAFE_ID_RE.test(aid)) {
        return { ok: false, toolName: name, error: 'Valid account_id is required.' }
      }
      return {
        ok: true,
        call: {
          name,
          args: { account_id: aid },
          label: `Check ${findAccountLabel(state, aid)}`,
          mutates: false,
          idempotencyKey: canonicalKey(name, { account_id: aid }),
          confirm: null
        }
      }
    }

    case 'enable_posting': {
      if (!onlyAllowedKeys(args, ['account_id', 'posting'])) {
        return { ok: false, toolName: name, error: 'Unexpected argument for enable_posting.' }
      }
      const aid = safeString(args.account_id, 80)
      if (!aid || !SAFE_ID_RE.test(aid) || typeof args.posting !== 'boolean') {
        return { ok: false, toolName: name, error: 'enable_posting requires account_id and boolean posting.' }
      }
      if (!state.accounts.some((a) => a.id === aid)) {
        return { ok: false, toolName: name, error: `No connected account matches "${aid}".` }
      }
      const who = findAccountLabel(state, aid)
      const clean = { account_id: aid, posting: args.posting }
      const confirm: ConfirmationSpec | null = args.posting
        ? {
            kind: 'enable_posting',
            title: `Turn automatic posting ON for ${who}`,
            detail: `PublikClip will be allowed to publish approved clips automatically to ${who} under your daily limits.`,
            confirmLabel: 'Turn posting on'
          }
        : null
      return {
        ok: true,
        call: {
          name,
          args: clean,
          label: args.posting ? `Turn posting on for ${who}` : `Pause posting for ${who}`,
          mutates: true,
          idempotencyKey: canonicalKey(name, clean),
          confirm
        }
      }
    }

    case 'remove_account': {
      if (!onlyAllowedKeys(args, ['account_id', 'purge'])) {
        return { ok: false, toolName: name, error: 'Unexpected argument for remove_account.' }
      }
      const aid = safeString(args.account_id, 80)
      if (!aid || !SAFE_ID_RE.test(aid)) {
        return { ok: false, toolName: name, error: 'Valid account_id is required.' }
      }
      if (args.purge !== undefined && typeof args.purge !== 'boolean') {
        return { ok: false, toolName: name, error: 'purge must be a boolean.' }
      }
      if (!state.accounts.some((a) => a.id === aid)) {
        return { ok: false, toolName: name, error: `No connected account matches "${aid}".` }
      }
      const who = findAccountLabel(state, aid)
      const clean: Record<string, unknown> = { account_id: aid, purge: Boolean(args.purge) }
      return {
        ok: true,
        call: {
          name,
          args: clean,
          label: `Remove ${who}`,
          mutates: true,
          idempotencyKey: canonicalKey(name, clean),
          confirm: {
            kind: 'remove_account',
            title: `Remove ${who}`,
            detail: args.purge
              ? `This removes ${who} and deletes its saved local browser profile.`
              : `This removes ${who} from PublikClip and stops posting to it.`,
            confirmLabel: 'Remove account',
            danger: true
          }
        }
      }
    }

    case 'connect_platform': {
      if (!onlyAllowedKeys(args, ['marketplace', 'link_accounts'])) {
        return { ok: false, toolName: name, error: 'Unexpected argument for connect_platform.' }
      }
      const mk = typeof args.marketplace === 'string' ? canonicalPayoutSite(args.marketplace) ?? '' : ''
      if (mk === 'clipping') {
        return {
          ok: false,
          toolName: name,
          error: 'CLIPPING terms (section 4) forbid automated browsers. Open clipping.net in your normal browser and click "I am connected" on Campaigns.'
        }
      }
      if (!MARKETPLACES.has(mk as MarketplaceName)) {
        return { ok: false, toolName: name, error: 'Clipping platform must be clipster, vyro, tryshoot, or contentrewards.' }
      }
      if (args.link_accounts !== undefined && typeof args.link_accounts !== 'boolean') {
        return { ok: false, toolName: name, error: 'link_accounts must be a boolean.' }
      }
      const link = Boolean(args.link_accounts)
      const clean = { marketplace: mk as MarketplaceName, link_accounts: link }
      return {
        ok: true,
        call: {
          name,
          args: clean,
          label: link ? `Link accounts on ${PRETTY_MARKETPLACES[mk as MarketplaceName]}` : `Connect ${PRETTY_MARKETPLACES[mk as MarketplaceName]}`,
          mutates: true,
          idempotencyKey: canonicalKey(name, clean),
          confirm: null
        }
      }
    }

    case 'set_platform_clips': {
      if (!onlyAllowedKeys(args, ['marketplace', 'new_clips'])) {
        return { ok: false, toolName: name, error: 'Unexpected argument for set_platform_clips.' }
      }
      const mk = typeof args.marketplace === 'string' ? canonicalPayoutSite(args.marketplace) ?? '' : ''
      if (!MARKETPLACES.has(mk as MarketplaceName) || typeof args.new_clips !== 'boolean') {
        return { ok: false, toolName: name, error: 'Provide marketplace (clipster, vyro, clipping, tryshoot, contentrewards) and boolean new_clips.' }
      }
      const clean = { marketplace: mk as MarketplaceName, new_clips: args.new_clips }
      return {
        ok: true,
        call: {
          name,
          args: clean,
          label: `${args.new_clips ? 'Enable' : 'Pause'} new clips from ${PRETTY_MARKETPLACES[mk as MarketplaceName]}`,
          mutates: true,
          idempotencyKey: canonicalKey(name, clean),
          confirm: null
        }
      }
    }

    case 'set_topics': {
      if (!onlyAllowedKeys(args, ['topics', 'account_id'])) {
        return { ok: false, toolName: name, error: 'Unexpected argument for set_topics.' }
      }
      const rawList = Array.isArray(args.topics)
        ? args.topics
        : typeof args.topics === 'string'
          ? args.topics.split(',')
          : null
      if (!rawList) {
        return { ok: false, toolName: name, error: 'topics must be a list of topic names.' }
      }
      const cleaned: string[] = []
      const seen = new Set<string>()
      for (const item of rawList) {
        const s = safeString(item, 60)
        if (!s) continue
        const k = s.toLowerCase()
        if (!seen.has(k)) {
          seen.add(k)
          cleaned.push(s)
        }
      }
      if (cleaned.length < 1 || cleaned.length > 12) {
        return { ok: false, toolName: name, error: 'Provide between 1 and 12 topics.' }
      }
      let accountId: string | undefined
      if (args.account_id !== undefined && args.account_id !== null && args.account_id !== '') {
        const aid = safeString(args.account_id, 80)
        if (!aid || !SAFE_ID_RE.test(aid)) {
          return { ok: false, toolName: name, error: 'Invalid account_id.' }
        }
        accountId = aid
      }
      const clean: Record<string, unknown> = accountId ? { topics: cleaned, account_id: accountId } : { topics: cleaned }
      return {
        ok: true,
        call: {
          name,
          args: clean,
          label: `Set topics: ${cleaned.join(', ')}`,
          mutates: true,
          idempotencyKey: canonicalKey(name, clean),
          confirm: null
        }
      }
    }

    case 'list_campaigns': {
      if (!onlyAllowedKeys(args, ['source', 'search', 'scout'])) {
        return { ok: false, toolName: name, error: 'Unexpected argument for list_campaigns.' }
      }
      const clean: Record<string, unknown> = {}
      if (args.source !== undefined && args.source !== null && args.source !== '') {
        const src = typeof args.source === 'string' ? canonicalPayoutSite(args.source) ?? '' : ''
        if (!MARKETPLACES.has(src as MarketplaceName)) {
          return { ok: false, toolName: name, error: 'source must be clipster, vyro, clipping, tryshoot, or contentrewards.' }
        }
        clean.source = src
      }
      if (args.search !== undefined && args.search !== null && args.search !== '') {
        const q = safeString(args.search, 80)
        if (!q) return { ok: false, toolName: name, error: 'Invalid campaign search text.' }
        clean.search = q
      }
      if (args.scout !== undefined) {
        if (typeof args.scout !== 'boolean') return { ok: false, toolName: name, error: 'scout must be boolean.' }
        clean.scout = args.scout
      }
      return {
        ok: true,
        call: {
          name,
          args: clean,
          label: clean.scout ? 'Refresh available campaigns' : 'Check available campaigns',
          mutates: false,
          idempotencyKey: canonicalKey(name, clean),
          confirm: null
        }
      }
    }

    case 'set_campaign': {
      if (!onlyAllowedKeys(args, ['campaign_id', 'action'])) {
        return { ok: false, toolName: name, error: 'Unexpected argument for set_campaign.' }
      }
      const cid = safeString(args.campaign_id, 80)
      const act = typeof args.action === 'string' ? args.action.trim().toLowerCase() : ''
      if (!cid || !SAFE_ID_RE.test(cid) || (act !== 'work' && act !== 'skip')) {
        return { ok: false, toolName: name, error: 'set_campaign requires campaign_id and action (work or skip).' }
      }
      const clean = { campaign_id: cid, action: act }
      return {
        ok: true,
        call: {
          name,
          args: clean,
          label: act === 'work' ? `Work campaign ${cid}` : `Skip campaign ${cid}`,
          mutates: true,
          idempotencyKey: canonicalKey(name, clean),
          confirm: null
        }
      }
    }

    case 'set_profit_profile': {
      if (!onlyAllowedKeys(args, ['profile', 'enabled'])) {
        return { ok: false, toolName: name, error: 'Unexpected argument for set_profit_profile.' }
      }
      const prof = typeof args.profile === 'string' ? args.profile.trim().toLowerCase() : ''
      if (!PROFILES.has(prof as ProfitProfile)) {
        return { ok: false, toolName: name, error: 'profile must be max, steady, bold, or wins.' }
      }
      if (args.enabled !== undefined && typeof args.enabled !== 'boolean') {
        return { ok: false, toolName: name, error: 'enabled must be boolean.' }
      }
      const clean: Record<string, unknown> =
        args.enabled !== undefined ? { profile: prof, enabled: args.enabled } : { profile: prof }
      return {
        ok: true,
        call: {
          name,
          args: clean,
          label: `Set campaign picking profile to ${prof}`,
          mutates: true,
          idempotencyKey: canonicalKey(name, clean),
          confirm: null
        }
      }
    }

    case 'set_limits': {
      if (!onlyAllowedKeys(args, ['paid_per_day', 'posting_hours', 'min_gap_minutes', 'disk_cap_gb', 'hold_new_clips'])) {
        return { ok: false, toolName: name, error: 'Unexpected argument for set_limits.' }
      }
      const clean: Record<string, unknown> = {}
      const parts: string[] = []
      if (args.paid_per_day !== undefined) {
        const n = safeInt(args.paid_per_day, 1, 2)
        if (n === null) return { ok: false, toolName: name, error: 'paid_per_day must be 1 or 2 (the bot daily safety cap).' }
        clean.paid_per_day = n
        parts.push(`${n}/day`)
      }
      if (args.posting_hours !== undefined) {
        const h = safeString(args.posting_hours, 20)
        if (!h || !HOURS_RE.test(h)) {
          return { ok: false, toolName: name, error: 'posting_hours must use HH:MM-HH:MM (24-hour format).' }
        }
        clean.posting_hours = h
        parts.push(`hours ${h}`)
      }
      if (args.min_gap_minutes !== undefined) {
        const n = safeInt(args.min_gap_minutes, 5, 180)
        if (n === null) return { ok: false, toolName: name, error: 'min_gap_minutes must be between 5 and 180.' }
        clean.min_gap_minutes = n
        parts.push(`${n}m gap`)
      }
      if (args.disk_cap_gb !== undefined) {
        const n = safeInt(args.disk_cap_gb, 1, 500)
        if (n === null) return { ok: false, toolName: name, error: 'disk_cap_gb must be between 1 and 500.' }
        clean.disk_cap_gb = n
        parts.push(`${n} GB cap`)
      }
      if (args.hold_new_clips !== undefined) {
        if (typeof args.hold_new_clips !== 'boolean') {
          return { ok: false, toolName: name, error: 'hold_new_clips must be boolean.' }
        }
        clean.hold_new_clips = args.hold_new_clips
        parts.push(args.hold_new_clips ? 'hold new clips' : 'auto-queue clips')
      }
      if (Object.keys(clean).length === 0) {
        return { ok: false, toolName: name, error: 'set_limits requires at least one limit field.' }
      }
      return {
        ok: true,
        call: {
          name,
          args: clean,
          label: `Set limits (${parts.join(', ')})`,
          mutates: true,
          idempotencyKey: canonicalKey(name, clean),
          confirm: null
        }
      }
    }

    case 'set_appeals_mode': {
      if (!onlyAllowedKeys(args, ['mode', 'about'])) {
        return { ok: false, toolName: name, error: 'Unexpected argument for set_appeals_mode.' }
      }
      const mode = typeof args.mode === 'string' ? args.mode.trim().toLowerCase() : ''
      if (!APPEAL_MODES.has(mode as AppealMode)) {
        return { ok: false, toolName: name, error: 'Appeals mode must be auto, ask, or off.' }
      }
      const clean: Record<string, unknown> = { mode }
      if (args.about !== undefined && args.about !== null && args.about !== '') {
        const about = safeString(args.about, 240)
        if (!about) return { ok: false, toolName: name, error: 'about must be plain text under 240 characters.' }
        clean.about = about
      }
      const pretty: Record<AppealMode, string> = { auto: 'Automatic', ask: 'Ask me first', off: 'Off' }
      return {
        ok: true,
        call: {
          name,
          args: clean,
          label: `Set appeals mode to ${pretty[mode as AppealMode]}`,
          mutates: true,
          idempotencyKey: canonicalKey(name, clean),
          confirm: null
        }
      }
    }

    case 'send_appeal': {
      if (!onlyAllowedKeys(args, ['appeal_id'])) {
        return { ok: false, toolName: name, error: 'Unexpected argument for send_appeal.' }
      }
      const aid = safeString(args.appeal_id, 80)
      if (!aid || !SAFE_ID_RE.test(aid)) {
        return { ok: false, toolName: name, error: 'Valid appeal_id is required.' }
      }
      const clean = { appeal_id: aid }
      return {
        ok: true,
        call: {
          name,
          args: clean,
          label: `Send appeal ${aid}`,
          mutates: true,
          idempotencyKey: canonicalKey(name, clean),
          confirm: {
            kind: 'send_appeal',
            title: `Send appeal ${aid}`,
            detail: `PublikClip will submit appeal ${aid} directly to the platform now.`,
            confirmLabel: 'Send appeal'
          }
        }
      }
    }

    case 'start_bot': {
      if (!onlyAllowedKeys(args, [])) {
        return { ok: false, toolName: name, error: 'start_bot takes no arguments.' }
      }
      const postingAccounts = state.accounts.filter((a) => a.posting).map((a) => findAccountLabel(state, a.id))
      const detail =
        postingAccounts.length > 0
          ? `Starts the local posting bot on this computer. Automatic posting is ON for: ${postingAccounts.join(', ')}.`
          : 'Starts the local posting bot on this computer. Posting is still OFF on every account until you turn it on.'
      return {
        ok: true,
        call: {
          name,
          args: {},
          label: 'Start the posting bot',
          mutates: true,
          idempotencyKey: canonicalKey(name, {}),
          confirm: {
            kind: 'start_bot',
            title: 'Start the posting bot',
            detail,
            confirmLabel: 'Start bot'
          }
        }
      }
    }

    case 'stop_bot': {
      if (!onlyAllowedKeys(args, [])) {
        return { ok: false, toolName: name, error: 'stop_bot takes no arguments.' }
      }
      return {
        ok: true,
        call: {
          name,
          args: {},
          label: 'Stop the posting bot',
          mutates: true,
          idempotencyKey: canonicalKey(name, {}),
          confirm: null
        }
      }
    }
  }
}

/**
 * Checks whether the live app state already satisfies a mutating step so we never run
 * the exact same step twice unnecessarily (CH8).
 */
export function isAlreadySatisfied(
  call: ValidatedToolCall,
  state: LiveSetupState,
  completedKeys: string[]
): boolean {
  if (!call.mutates || !completedKeys.includes(call.idempotencyKey)) {
    return false
  }
  switch (call.name) {
    case 'set_ai_engine':
      return state.engine === call.args.engine
    case 'enable_posting': {
      const acct = state.accounts.find((a) => a.id === call.args.account_id)
      return Boolean(acct && acct.posting === call.args.posting)
    }
    case 'remove_account':
      return !state.accounts.some((a) => a.id === call.args.account_id)
    case 'set_platform_clips': {
      const m = state.marketplaces.find((x) => x.name === call.args.marketplace)
      return Boolean(m && m.new_clips === call.args.new_clips)
    }
    case 'set_topics': {
      const wanted = ((call.args.topics as string[]) || []).map((t) => t.toLowerCase())
      if (call.args.account_id) {
        const cur = (state.topics.by_account[String(call.args.account_id)] || '').toLowerCase()
        return wanted.every((w) => cur.includes(w))
      }
      const cur = state.topics.preferred.map((t) => t.toLowerCase())
      return wanted.length === cur.length && wanted.every((w, i) => cur[i] === w)
    }
    case 'set_limits': {
      if (call.args.paid_per_day !== undefined && state.limits.paid_per_day !== call.args.paid_per_day) return false
      if (call.args.posting_hours !== undefined && state.limits.posting_hours !== call.args.posting_hours) return false
      if (call.args.min_gap_minutes !== undefined && state.limits.min_gap_minutes !== call.args.min_gap_minutes) return false
      if (call.args.disk_cap_gb !== undefined && state.limits.disk_cap_gb !== call.args.disk_cap_gb) return false
      if (call.args.hold_new_clips !== undefined && state.limits.hold_new_clips !== call.args.hold_new_clips) return false
      return true
    }
    case 'set_appeals_mode':
      return state.appeals.mode === call.args.mode && (call.args.about === undefined || state.appeals.about === call.args.about)
    case 'set_profit_profile':
      return state.profit.profile === call.args.profile
    case 'start_bot':
      return state.botRunning
    case 'stop_bot':
      return !state.botRunning
    case 'read_business_context': {
      const raw = String(call.args.source || '').toLowerCase().replace(/^https?:\/\//, '').replace(/\/+$/, '')
      return state.businessSources.some(
        (s) => s.input.toLowerCase().includes(raw) || s.url.toLowerCase().includes(raw)
      )
    }
    default:
      return false
  }
}

/**
 * Serializes real app/bot state for the model with untrusted external text strictly wrapped (CH3, CH7).
 */
export function buildModelStateSnapshot(state: LiveSetupState): Record<string, unknown> {
  return {
    ai_engine: state.engine,
    publik_ready: Boolean(state.publik?.signed_in && !state.publik?.last_call?.needs_credit),
    publik_needs_credit: Boolean(state.publik?.last_call?.needs_credit),
    has_gemini_key: state.hasGeminiKey,
    ollama_running: state.ollamaRunning,
    browser_ready: state.browserReady,
    bot_running: state.botRunning,
    next_stage: state.nextStage,
    accounts: state.accounts.map((a) => ({
      id: a.id,
      platform: a.platform,
      handle: wrapUntrustedData(`account:${a.id}`, a.handle, 80),
      state: a.state,
      active: a.active,
      posting: a.posting,
      niche: a.niche,
      lane: a.lane
    })),
    business_sources: state.businessSources.map((s) => ({
      id: s.id,
      kind: s.kind,
      name: wrapUntrustedData(`site:${s.id}`, s.name, 80),
      summary: wrapUntrustedData(`site:${s.id}`, s.summary, 240)
    })),
    platforms: state.marketplaces.map((m) => ({
      name: m.name,
      connected: Boolean(state.connectedPlatforms[m.name]),
      new_clips: m.new_clips,
      linked_accounts: (m.accounts || []).map((a) => ({
        id: a.id,
        platform: a.platform,
        state: a.state
      }))
    })),
    topics: state.topics,
    limits: state.limits,
    appeals: {
      mode: state.appeals.mode,
      pending_count: state.appeals.pendingCount
    },
    profit: state.profit,
    campaigns_preview: state.campaigns.slice(0, 8).map((c) => ({
      id: c.id,
      source: c.source,
      rate: c.rate,
      joined: c.joined,
      title: wrapUntrustedData(`campaign:${c.id}`, c.title, 120)
    }))
  }
}

export interface SetupSummary {
  items: { label: string; value: string; ready: boolean }[]
  nextSteps: string[]
}

export function buildSetupSummary(state: LiveSetupState): SetupSummary {
  const engineName: Record<AiEngine, string> = {
    publik: 'Publik API',
    claude: 'Claude Code',
    gemini: 'Gemini key',
    ollama: 'Local Ollama'
  }
  const connectedAccounts = state.accounts.filter((a) => a.state === 'connected')
  const postingOn = state.accounts.filter((a) => a.posting)
  const linkedMkts = state.marketplaces.filter((m) => state.connectedPlatforms[m.name] || (m.accounts || []).some((a) => a.state === 'linked'))

  const items = [
    {
      label: 'AI engine',
      value: engineName[state.engine] || state.engine,
      ready: true
    },
    {
      label: 'Business context',
      value:
        state.businessSources.length > 0
          ? state.businessSources.map((s) => s.name || s.input).join(', ')
          : 'Not added yet',
      ready: state.businessSources.length > 0
    },
    {
      label: 'Social accounts',
      value:
        state.accounts.length > 0
          ? `${state.accounts.length} added (${connectedAccounts.length} signed in, ${postingOn.length} posting on)`
          : 'None connected yet',
      ready: connectedAccounts.length > 0
    },
    {
      label: 'Clipping platforms',
      value:
        linkedMkts.length > 0
          ? linkedMkts.map((m) => PRETTY_MARKETPLACES[m.name as MarketplaceName] ?? m.name).join(', ')
          : 'None linked yet',
      ready: linkedMkts.length > 0
    },
    {
      label: 'Topics',
      value: state.topics.preferred.length > 0 ? state.topics.preferred.join(', ') : 'General (default)',
      ready: state.topics.preferred.length > 0
    },
    {
      label: 'Daily limits',
      value: state.limits.paid_per_day
        ? `${state.limits.paid_per_day} clips/day, ${state.limits.posting_hours || '09:00-23:00'}`
        : 'Default limits',
      ready: Boolean(state.limits.paid_per_day)
    },
    {
      label: 'Appeals',
      value: state.appeals.mode === 'auto' ? 'Automatic' : state.appeals.mode === 'off' ? 'Off' : 'Ask me first',
      ready: true
    },
    {
      label: 'Posting bot',
      value: state.botRunning ? 'Running' : 'Stopped',
      ready: state.botRunning
    }
  ]

  const nextSteps: string[] = []
  if (connectedAccounts.length === 0) {
    nextSteps.push('Connect at least one YouTube, Instagram, or TikTok account from Home or by chat.')
  } else if (postingOn.length === 0) {
    nextSteps.push('Turn posting on for an account when you are ready for clips to publish automatically.')
  }
  if (linkedMkts.length === 0) {
    nextSteps.push('Connect Vyro, Clipster, or Content Rewards in Campaigns to pull paid clipping briefs.')
  }
  if (!state.botRunning) {
    nextSteps.push('Start the bot from Home whenever you want the schedule to run.')
  } else {
    nextSteps.push('Watch Home for new clips, views, and anything that needs your sign-in or approval.')
  }
  nextSteps.push('You can reopen Set up by chat anytime from Home or Settings to adjust anything.')

  return { items, nextSteps }
}
