import type {
  AiEngine,
  AppealMode,
  BotLimitsChange,
  BotMarketplaceSetting,
  BotPlatform,
  BotSigninChannel,
  BusinessSocialKind,
  BusinessSource,
  MarketplaceName,
  ProfitProfile,
  PublikStatus
} from '../types'

export const MAX_MODEL_TURNS = 24
export const MAX_SETUP_COST_MICROS = 250_000 // $0.25

export type StepStatus = 'running' | 'done' | 'needs_you' | 'failed'

export type ChatToolName =
  | 'get_state'
  | 'set_ai_engine'
  | 'read_business_context'
  | 'connect_account'
  | 'check_account'
  | 'enable_posting'
  | 'remove_account'
  | 'connect_platform'
  | 'set_platform_clips'
  | 'set_topics'
  | 'list_campaigns'
  | 'set_campaign'
  | 'set_profit_profile'
  | 'set_limits'
  | 'set_appeals_mode'
  | 'send_appeal'
  | 'start_bot'
  | 'stop_bot'

export interface ValidatedToolCall {
  name: ChatToolName
  args: Record<string, unknown>
  label: string
  mutates: boolean
  idempotencyKey: string
  confirm: ConfirmationSpec | null
}

export interface ConfirmationSpec {
  kind: 'enable_posting' | 'start_bot' | 'paid_read_or_spend' | 'remove_account' | 'send_appeal'
  title: string
  detail: string
  confirmLabel: string
  danger?: boolean
}

export interface ChatStep {
  id: string
  tool: ChatToolName | 'invalid_tool'
  label: string
  status: StepStatus
  detail?: string
  error?: string
  args: Record<string, unknown>
  idempotencyKey: string
  confirm?: ConfirmationSpec | null
  signinSessionId?: string | null
  signinPlatform?: BotPlatform | null
  channels?: BotSigninChannel[]
  retryable?: boolean
  createdAt: number
}

export interface ChatMessage {
  id: string
  role: 'user' | 'assistant' | 'system'
  text: string
  createdAt: number
}

export interface LiveAccountRow {
  id: string
  platform: BotPlatform
  handle: string
  state: string
  active: boolean
  posting: boolean
  niche: string
  lane: string
}

export interface LiveCampaignRow {
  id: string
  title: string
  source: string
  rate: string
  joined: boolean
  action?: string | null
}

export interface LiveSetupState {
  engine: AiEngine
  publik: PublikStatus | null
  hasGeminiKey: boolean
  ollamaRunning: boolean
  browserReady: boolean
  botRunning: boolean
  botInstalled: boolean
  accounts: LiveAccountRow[]
  businessSources: BusinessSource[]
  marketplaces: BotMarketplaceSetting[]
  connectedPlatforms: Record<string, boolean>
  topics: {
    preferred: string[]
    lanes: string[]
    by_account: Record<string, string>
  }
  limits: BotLimitsChange
  appeals: {
    mode: AppealMode
    about: string
    pendingCount: number
  }
  profit: {
    profile: ProfitProfile | null
    enabled: boolean | null
  }
  campaigns: LiveCampaignRow[]
  nextStage: string
  botError: string | null
}

export interface AiIssueBanner {
  code: 'needs_credit' | 'missing_key' | 'auth_required' | 'claude_missing' | 'ollama_unavailable' | 'server_unreachable' | 'rate_limited' | 'cap_reached'
  message: string
  actionLabel: string
  actionKind: 'add_credit' | 'enter_gemini_key' | 'switch_publik' | 'open_ai_settings' | 'guided_only'
  topUpUrl?: string | null
}

export type GuidedStage =
  | 'welcome'
  | 'ai'
  | 'business'
  | 'accounts'
  | 'platforms'
  | 'topics'
  | 'limits'
  | 'appeals'
  | 'launch'
  | 'summary'

export interface ChatSetupSession {
  version: 1
  messages: ChatMessage[]
  steps: ChatStep[]
  quickReplies: string[]
  turnCount: number
  estimatedMicros: number
  completedKeys: string[]
  guidedMode: boolean
  guidedStage: GuidedStage
  finished: boolean
  aiIssue: AiIssueBanner | null
  updatedAt: number
}

export interface ModelTurnResponse {
  ok: boolean
  engine?: string
  reply?: string
  tool_calls?: unknown[]
  quick_replies?: string[]
  done?: boolean
  cost_micros?: number
  code?: string
  error?: string
  top_up_url?: string | null
}

export interface ChatSetupAdapter {
  readLiveState: () => Promise<LiveSetupState>
  loadSession: () => Promise<ChatSetupSession | null>
  saveSession: (session: ChatSetupSession) => Promise<boolean>
  resetSession: () => Promise<boolean>
  modelTurn: (req: {
    engine: AiEngine
    messages: { role: 'user' | 'assistant'; content: string }[]
    stateJson: Record<string, unknown>
    toolsJson: unknown[]
  }) => Promise<ModelTurnResponse>
  cancelModelTurn: () => Promise<void>
  setAiEngine: (engine: AiEngine) => Promise<{ ok: boolean; error?: string }>
  readBusinessContext: (
    source: string,
    platform?: BusinessSocialKind
  ) => Promise<{ ok: boolean; summary?: string; source?: BusinessSource; chargeMicros?: number; error?: string; code?: string; topUpUrl?: string | null }>
  startAccountSignin: (
    platform: BotPlatform,
    accountId?: string
  ) => Promise<{ ok: boolean; sessionId?: string; error?: string }>
  pollAccountSignin: (sessionId: string) => Promise<{
    ok: boolean
    status?: string
    detail?: string | null
    channels?: BotSigninChannel[]
    handleSeen?: string | null
    accountId?: string | null
    error?: string | null
  }>
  pickAccountChannel: (
    sessionId: string,
    channelId: string,
    handle?: string
  ) => Promise<{ ok: boolean; handle?: string; error?: string }>
  cancelAccountSignin: (sessionId: string) => Promise<{ ok: boolean; error?: string }>
  checkAccount: (accountId: string) => Promise<{ ok: boolean; state?: string; error?: string }>
  setAccountPosting: (accountId: string, posting: boolean) => Promise<{ ok: boolean; error?: string }>
  removeAccount: (accountId: string, purge?: boolean) => Promise<{ ok: boolean; error?: string }>
  connectPlatform: (
    marketplace: MarketplaceName,
    linkAccounts?: boolean
  ) => Promise<{ ok: boolean; detail?: string; error?: string }>
  setPlatformClips: (marketplace: MarketplaceName, newClips: boolean) => Promise<{ ok: boolean; error?: string }>
  setTopics: (topics: string[], accountId?: string) => Promise<{ ok: boolean; topics?: string[]; error?: string }>
  listCampaigns: (opts: {
    source?: MarketplaceName
    search?: string
    scout?: boolean
  }) => Promise<{ ok: boolean; campaigns?: LiveCampaignRow[]; error?: string }>
  setCampaign: (campaignId: string, action: 'work' | 'skip') => Promise<{ ok: boolean; error?: string }>
  setProfitProfile: (profile: ProfitProfile, enabled?: boolean) => Promise<{ ok: boolean; error?: string }>
  setLimits: (args: {
    posting_hours?: string
    paid_per_day?: number
    min_gap_minutes?: number
    disk_cap_gb?: number
    hold_new_clips?: boolean
  }) => Promise<{ ok: boolean; error?: string }>
  setAppealsMode: (mode: AppealMode, about?: string) => Promise<{ ok: boolean; error?: string }>
  sendAppeal: (appealId: string) => Promise<{ ok: boolean; error?: string }>
  startBot: () => Promise<{ ok: boolean; error?: string }>
  stopBot: () => Promise<{ ok: boolean; error?: string }>
  openTopUp?: (url: string) => Promise<void>
}
