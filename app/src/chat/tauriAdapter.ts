import { isTauri } from '@tauri-apps/api/core'
import { listen } from '@tauri-apps/api/event'
import { openUrl } from '@tauri-apps/plugin-opener'
import { ai, api, bot, businessContext, chatSetup } from '../api'
import { getBotBridge } from '../accounts/bridge'
import { engineChoice } from '../accounts/engineChoice'
import { refreshBotApp, setLlmEngine } from '../accounts/useBotApp'
import type { AiEngine, AppealMode, BotMarketplaceSetting, BotPlatform, BusinessSocialKind, MarketplaceName, ProfitProfile } from '../types'
import type { ChatSetupAdapter, ChatSetupSession, LiveAccountRow, LiveCampaignRow, LiveSetupState } from './types'

const STORAGE_KEY = 'publikclip:chat-setup:v1'

function isValidEngine(v: unknown): v is AiEngine {
  return v === 'publik' || v === 'claude' || v === 'gemini' || v === 'ollama'
}

export function createTauriChatAdapter(): ChatSetupAdapter {
  let localTopicsFallback: string[] = []

  return {
    async readLiveState(): Promise<LiveSetupState> {
      const inTauri = isTauri()
      const bridge = getBotBridge()

      const [
        setupStateAns,
        publikStatus,
        setupInfo,
        aiEng,
        ollamaOk,
        bizResp,
        connResp
      ] = await Promise.all([
        inTauri ? bot.setupState().catch(() => null) : Promise.resolve(null),
        inTauri ? api.publikStatus().catch(() => null) : Promise.resolve(null),
        inTauri ? api.setupState().catch(() => null) : Promise.resolve(null),
        inTauri ? ai.engine().catch(() => null) : Promise.resolve(null),
        inTauri ? api.checkOllama().catch(() => false) : Promise.resolve(false),
        inTauri ? businessContext.list().catch(() => null) : Promise.resolve(null),
        inTauri ? api.connections().catch(() => null) : Promise.resolve(null)
      ])

      let accounts: LiveAccountRow[] = []
      let limits: LiveSetupState['limits'] = {}
      let marketplaces: BotMarketplaceSetting[] = []
      let appeals: LiveSetupState['appeals'] = { mode: 'ask', about: '', pendingCount: 0 }
      let profit: LiveSetupState['profit'] = { profile: null, enabled: null }
      let topics: LiveSetupState['topics'] = { preferred: localTopicsFallback, lanes: [], by_account: {} }
      let botRunning = false
      let botInstalled = true
      let browserReady = false
      let nextStage = 'choose_llm'
      let engine: AiEngine = 'publik'
      let botError: string | null = null

      if (setupStateAns && setupStateAns.ok) {
        if (isValidEngine(setupStateAns.llm)) engine = setupStateAns.llm
        botRunning = Boolean(setupStateAns.bot?.running)
        browserReady = Boolean(setupStateAns.browser_ready)
        nextStage = String(setupStateAns.stage || 'running')
        limits = setupStateAns.limits || {}
        marketplaces = Array.isArray(setupStateAns.marketplaces) ? setupStateAns.marketplaces : []
        if (setupStateAns.appeals) {
          appeals = {
            mode: (setupStateAns.appeals.mode as AppealMode) || 'ask',
            about: String(setupStateAns.appeals.about || ''),
            pendingCount: Number(setupStateAns.appeals.pending_count || 0)
          }
        }
        if (setupStateAns.profit) {
          profit = {
            profile: (setupStateAns.profit.profile as ProfitProfile | null) ?? null,
            enabled: setupStateAns.profit.enabled ?? null
          }
        }
        if (setupStateAns.topics) {
          topics = {
            preferred: Array.isArray(setupStateAns.topics.preferred) ? setupStateAns.topics.preferred : [],
            lanes: Array.isArray(setupStateAns.topics.lanes) ? setupStateAns.topics.lanes : [],
            by_account: setupStateAns.topics.by_account || {}
          }
        }
        accounts = (setupStateAns.accounts || []).map((a) => ({
          id: a.id,
          platform: a.platform,
          handle: a.handle,
          state: a.state,
          active: Boolean(a.active),
          posting: Boolean(a.posting),
          niche: a.niche || '',
          lane: a.lane || 'general'
        }))
      } else {
        // Fallback when running against an older synced bot or non-Tauri preview harness
        const [st, lim, mkts] = await Promise.all([
          bridge.status().catch(() => null),
          inTauri ? bot.limitsGet().catch(() => null) : Promise.resolve(null),
          inTauri ? bot.marketplacesGet().catch(() => null) : Promise.resolve(null)
        ])
        if (st && st.ok) {
          if (isValidEngine(st.llm)) engine = st.llm
          botRunning = Boolean(st.bot?.running)
          botInstalled = Boolean(st.bot?.installed ?? true)
          accounts = (st.accounts || []).map((a) => ({
            id: a.id,
            platform: a.platform,
            handle: a.handle,
            state: a.state,
            active: Boolean(a.active),
            posting: Boolean(a.posting),
            niche: '',
            lane: 'general'
          }))
        } else if (st && !st.ok) {
          botError = st.error
        }
        if (lim && lim.ok) limits = { posting_hours: lim.posting_hours, paid_per_day: lim.paid_per_day, min_gap_minutes: lim.min_gap_minutes, disk_cap_gb: lim.disk_cap_gb, hold_new_clips: lim.hold_new_clips }
        if (mkts && mkts.ok) marketplaces = mkts.marketplaces
      }

      if (aiEng && aiEng.ok && isValidEngine(aiEng.engine)) {
        engine = aiEng.engine
      }

      const connectedPlatforms: Record<string, boolean> = {}
      if (connResp && connResp.ok && Array.isArray(connResp.connections)) {
        for (const c of connResp.connections) {
          connectedPlatforms[c.marketplace] = c.status === 'connected'
        }
      }

      return {
        engine,
        publik: publikStatus,
        hasGeminiKey: Boolean(setupInfo?.has_gemini_key),
        ollamaRunning: Boolean(ollamaOk),
        browserReady,
        botRunning,
        botInstalled,
        accounts,
        businessSources: Array.isArray(bizResp?.sources) ? bizResp.sources : [],
        marketplaces,
        connectedPlatforms,
        topics,
        limits,
        appeals,
        profit,
        campaigns: [],
        nextStage,
        botError
      }
    },

    async loadSession(): Promise<ChatSetupSession | null> {
      if (isTauri()) {
        const res = await chatSetup.load().catch(() => null)
        if (res && res.ok && res.session) {
          return res.session as ChatSetupSession
        }
      }
      try {
        const raw = window.localStorage.getItem(STORAGE_KEY)
        if (!raw) return null
        return JSON.parse(raw) as ChatSetupSession
      } catch {
        return null
      }
    },

    async saveSession(session: ChatSetupSession): Promise<boolean> {
      if (isTauri()) {
        const res = await chatSetup.save(session).catch(() => null)
        if (res?.ok) return true
      }
      try {
        window.localStorage.setItem(STORAGE_KEY, JSON.stringify(session))
        return true
      } catch {
        return false
      }
    },

    async resetSession(): Promise<boolean> {
      if (isTauri()) {
        await chatSetup.reset().catch(() => null)
      }
      try {
        window.localStorage.removeItem(STORAGE_KEY)
      } catch {
        // ignore
      }
      return true
    },

    async modelTurn(req) {
      if (!isTauri()) {
        return {
          ok: false,
          code: 'server_unreachable',
          error: 'Desktop AI bridge is not attached in browser preview.'
        }
      }
      return chatSetup.turn(req.engine, req.messages, req.stateJson, req.toolsJson)
    },

    async cancelModelTurn() {
      if (isTauri()) {
        await chatSetup.cancel().catch(() => null)
      }
    },

    async setAiEngine(engine) {
      if (isTauri()) {
        if (engine === 'publik') {
          await api.publikSetChoice('publik').catch(() => null)
        } else {
          await api.publikSetChoice('own_key').catch(() => null)
        }
        const { answer } = await engineChoice(() => ai.setEngine(engine))
        void refreshBotApp()
        return answer.ok ? { ok: true } : { ok: false, error: answer.error }
      }
      const res = await setLlmEngine(engine)
      return res.ok ? { ok: true } : { ok: false, error: 'Could not switch AI engine.' }
    },

    async readBusinessContext(source, platform?: BusinessSocialKind) {
      if (!isTauri()) {
        return { ok: false, error: 'Business context reader needs the desktop app.' }
      }
      const res = await businessContext.read(source, { platform })
      if (!res.ok) {
        return {
          ok: false,
          error: res.error || 'Could not read that site or handle.',
          code: res.code,
          topUpUrl: res.top_up_url
        }
      }
      return {
        ok: true,
        source: res.source,
        summary: res.source?.summary || res.source?.name || 'Saved business context.',
        chargeMicros: res.charge_micros ?? res.source?.charge_micros ?? 0
      }
    },

    async startAccountSignin(platform: BotPlatform, accountId?: string) {
      const bridge = getBotBridge()
      const res = await bridge.accountSigninStart(platform, accountId)
      if (!res.ok) return { ok: false, error: res.error }
      return { ok: true, sessionId: res.session_id }
    },

    async pollAccountSignin(sessionId: string) {
      const bridge = getBotBridge()
      const res = await bridge.accountSigninStatus(sessionId)
      if (!res.ok) return { ok: false, error: res.error }
      return {
        ok: true,
        status: res.status,
        detail: res.detail,
        channels: res.channels,
        handleSeen: res.handle_seen,
        accountId: res.account?.id ?? null,
        error: res.error
      }
    },

    async pickAccountChannel(sessionId: string, channelId: string, handle?: string) {
      const bridge = getBotBridge()
      const res = await bridge.accountSigninPick(sessionId, channelId, handle)
      if (!res.ok) return { ok: false, error: res.error }
      void refreshBotApp()
      return { ok: true, handle: res.account?.handle }
    },

    async cancelAccountSignin(sessionId: string) {
      const bridge = getBotBridge()
      const res = await bridge.accountSigninCancel(sessionId)
      return res.ok ? { ok: true } : { ok: false, error: res.error }
    },

    async checkAccount(accountId: string) {
      const bridge = getBotBridge()
      const res = await bridge.accountCheck(accountId)
      void refreshBotApp()
      return res.ok ? { ok: true, state: res.state } : { ok: false, error: res.error }
    },

    async setAccountPosting(accountId: string, posting: boolean) {
      const bridge = getBotBridge()
      const res = await bridge.accountSet({ id: accountId, active: true, posting })
      void refreshBotApp()
      return res.ok ? { ok: true } : { ok: false, error: res.error }
    },

    async removeAccount(accountId: string, purge?: boolean) {
      const bridge = getBotBridge()
      const res = await bridge.accountRemove(accountId, Boolean(purge))
      void refreshBotApp()
      return res.ok ? { ok: true } : { ok: false, error: res.error }
    },

    async connectPlatform(marketplace: MarketplaceName, linkAccounts?: boolean) {
      if (!isTauri()) {
        return { ok: false, error: 'Platform sign-in needs the desktop app.' }
      }
      return new Promise((resolve) => {
        let done = false
        let unlisten: (() => void) | null = null
        const finish = (val: { ok: boolean; detail?: string; error?: string }) => {
          if (done) return
          done = true
          if (unlisten) unlisten()
          void refreshBotApp()
          resolve(val)
        }
        const timer = setTimeout(() => {
          finish({ ok: false, error: `Timed out waiting for ${marketplace} sign-in.` })
        }, 180_000)

        void listen<{ platform?: string; phase?: string; ok?: boolean; message?: string }>('connection-event', (ev) => {
          const p = ev.payload
          if (!p || (p.platform && p.platform !== marketplace)) return
          if (p.phase === 'done' || p.phase === 'error' || p.phase === 'cancelled') {
            clearTimeout(timer)
            if (p.ok) {
              finish({ ok: true, detail: p.message || `Connected ${marketplace}.` })
            } else {
              finish({ ok: false, error: p.message || `Could not connect ${marketplace}.` })
            }
          }
        })
          .then((fn) => {
            unlisten = fn
            return api.connectMarketplace(marketplace, Boolean(linkAccounts))
          })
          .catch((e) => {
            clearTimeout(timer)
            finish({ ok: false, error: e instanceof Error ? e.message : String(e) })
          })
      })
    },

    async setPlatformClips(marketplace: MarketplaceName, newClips: boolean) {
      const res = await bot.marketplacesSet({ name: marketplace, new_clips: newClips })
      void refreshBotApp()
      return res.ok ? { ok: true } : { ok: false, error: res.error }
    },

    async setTopics(topics: string[], accountId?: string) {
      const joined = topics.join(', ')
      if (isTauri()) {
        const res = await bot.topicsSet(joined, accountId)
        if (res.ok) {
          localTopicsFallback = res.topics?.preferred ?? topics
          return { ok: true, topics: localTopicsFallback }
        }
        // Graceful fallback if synced bot does not yet have topics-set
        if (res.code === 'bad_args' || res.code === 'unknown_verb') {
          localTopicsFallback = topics
          return { ok: true, topics }
        }
        return { ok: false, error: res.error }
      }
      localTopicsFallback = topics
      return { ok: true, topics }
    },

    async listCampaigns({ source, search, scout }) {
      if (!isTauri()) return { ok: true, campaigns: [] }
      if (scout) {
        await api.marketplaceScout().catch(() => null)
      }
      const res = await api.marketplaceCampaigns(source)
      if (!res.ok) return { ok: false, error: res.error || 'Could not load campaigns.' }
      let rows: LiveCampaignRow[] = (res.campaigns || []).map((c) => {
        const rates = Object.values(c.cpm_by_platform || {}).filter((n) => typeof n === 'number' && n > 0)
        const bestRate = rates.length > 0 ? Math.max(...rates) : 0
        return {
          id: String(c.id || ''),
          title: String(c.title || c.id || ''),
          source: String(c.source || ''),
          rate: bestRate > 0 ? `$${bestRate}/1k` : '',
          joined: c.status === 'joined' || c.status === 'working'
        }
      })
      if (search) {
        const q = search.toLowerCase()
        rows = rows.filter((c) => c.title.toLowerCase().includes(q) || c.source.toLowerCase().includes(q))
      }
      return { ok: true, campaigns: rows.slice(0, 12) }
    },

    async setCampaign(campaignId: string, action: 'work' | 'skip') {
      const res = await bot.setCampaign(campaignId, action)
      return res.ok ? { ok: true } : { ok: false, error: res.error }
    },

    async setProfitProfile(profile: ProfitProfile, enabled?: boolean) {
      const res = await bot.profitSet({ profile, enabled })
      return res.ok ? { ok: true } : { ok: false, error: res.error }
    },

    async setLimits(args) {
      const res = await bot.limitsSet({
        posting_hours: args.posting_hours,
        paid_per_day: args.paid_per_day,
        min_gap_minutes: args.min_gap_minutes,
        disk_cap_gb: args.disk_cap_gb,
        hold_new_clips: args.hold_new_clips
      })
      return res.ok ? { ok: true } : { ok: false, error: res.error }
    },

    async setAppealsMode(mode: AppealMode, about?: string) {
      const res = await bot.setAppealsSettings({ mode, about })
      return res.ok ? { ok: true } : { ok: false, error: res.error }
    },

    async sendAppeal(appealId: string) {
      const res = await bot.appealSend(appealId)
      return res.ok ? { ok: true } : { ok: false, error: res.error }
    },

    async startBot() {
      const bridge = getBotBridge()
      const res = await bridge.botStart()
      void refreshBotApp()
      return res.ok ? { ok: true } : { ok: false, error: res.error }
    },

    async stopBot() {
      const bridge = getBotBridge()
      const res = await bridge.botStop()
      void refreshBotApp()
      return res.ok ? { ok: true } : { ok: false, error: res.error }
    },

    async openTopUp(url: string) {
      if (isTauri() && /^https:\/\//i.test(url)) {
        await openUrl(url)
      }
    }
  }
}
