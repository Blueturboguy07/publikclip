// The faked computer behind the app. It stands at the one door the released app has: the Tauri
// `invoke`. `bot_app` answers as the bridge contract in the plan says, and remembers every call.
// A plain function with no imports, so a real browser can run the very same fake.
export function installFake(w, init = {}) {
  let ids = 0
  const fake = {
    calls: [],           // every bot_app call: { verb, args }
    other: [],           // every other command the app sent
    state: {
      bot: { installed: true, running: false, pid: null, posting_on: false },
      llm: 'publik',
      accounts: [],
      desk: null,     // the local bot's own status document
      remote: null,   // the owner's remote status file, when that second source is set up
      claude_installed: true,
      setup: { has_gemini_key: true, onboarded: true },
      publik: { signed_in: true, balance_micros: 5000000, api_url: 'https://publik.example' },
      ...init
    },
    // per verb: an answer (or a function of the args) used instead of the normal one
    answers: {},
    // the state account-check will find
    found: {},
    // optional scripted responses shifted on each account-signin-status call
    signinQueue: [],
    // discovered handle for handleless sign-in (string or (platform, accountId) => string)
    signinHandle: null,
    signinSessions: {},
    account(o = {}) {
      return {
        id: 'acc' + ++ids, platform: 'youtube', handle: 'Made Up Channel', state: 'connected', state_why: null,
        active: true, posting: false, posts_today: null, daily_cap: null, views: null, next_slot_at: null,
        last_checked_at: null, ...o
      }
    },
    of(verb) { return fake.calls.filter(c => c.verb === verb) }
  }
  const flags = args => {
    const out = {}
    for (let i = 0; i < args.length; i++) {
      if (!String(args[i]).startsWith('--')) continue
      const next = args[i + 1]
      if (next === undefined || String(next).startsWith('--')) out[String(args[i]).slice(2)] = true
      else out[String(args[i]).slice(2)] = String(args[++i])
    }
    return out
  }
  fake.flags = flags
  const no = (code, error) => ({ ok: false, code, error })
  const resolveHandle = (platform, existing) => {
    if (typeof fake.signinHandle === 'function') return fake.signinHandle(platform, existing?.id ?? null)
    if (typeof fake.signinHandle === 'string' && fake.signinHandle) return fake.signinHandle
    if (existing) return existing.handle
    return platform === 'youtube' ? 'Made Up Channel' : `zz_found_${platform}`
  }
  const normHandle = h => String(h || '').trim().replace(/^@+/, '').toLowerCase()
  const finishSigninAccount = (sess, handleOverride) => {
    const s = fake.state
    const resolvedHandle = handleOverride || resolveHandle(sess.platform, null)
    const existing = sess.accountId
      ? s.accounts.find(a => a.id === sess.accountId)
      : s.accounts.find(a => a.platform === sess.platform && normHandle(a.handle) === normHandle(resolvedHandle))
    if (existing) {
      existing.state = 'connected'
      existing.state_why = null
      existing.active = true
      return { account: { ...existing }, reconnected: true }
    }
    const a = fake.account({
      platform: sess.platform,
      handle: resolvedHandle,
      state: 'connected',
      active: true,
      posting: false
    })
    s.accounts.push(a)
    return { account: { ...a }, reconnected: false }
  }
  const bridge = (verb, args) => {
    const s = fake.state
    const f = flags(args)
    const one = () => s.accounts.find(a => a.id === f.id)
    if (verb === 'status') return { ok: true, bot: { ...s.bot }, llm: s.llm, accounts: s.accounts.map(a => ({ ...a })), desk: s.desk }
    if (verb === 'browser-status') {
      return {
        ok: true, ready: true, browser_kind: 'chromium', browser_label: 'Chromium',
        headless_checks: true, visible_window_reason: 'Sign in inside the browser window.', visible_window_note: ''
      }
    }
    if (verb === 'account-signin-start') {
      if (!['youtube', 'instagram', 'tiktok'].includes(f.platform)) return no('bad_platform', 'Made-up: bad platform')
      if (f.id && !s.accounts.find(a => a.id === f.id)) return no('no_account', 'Made-up: no such account')
      const sid = 'sig' + ++ids
      fake.signinSessions[sid] = { id: sid, platform: f.platform, accountId: f.id || null, channels: [] }
      return {
        ok: true, session_id: sid, platform: f.platform, status: 'waiting',
        browser_ready: true, browser_kind: 'chromium', visible_window: true,
        visible_window_reason: 'Sign in inside the browser window.', detail: null
      }
    }
    if (verb === 'account-signin-status') {
      const sess = fake.signinSessions[f.session]
      if (!sess) return no('no_session', 'Made-up: no such sign-in session')
      const base = {
        ok: true, session_id: sess.id, platform: sess.platform, status: 'waiting',
        progress_pct: null, detail: null, browser_kind: 'chromium', browser_label: 'Chromium',
        visible_window: true, visible_window_reason: 'Sign in inside the browser window.',
        channels: [], account: null, handle_seen: null, expected_handle: null,
        reconnected: false, error: null, code: null
      }
      if (fake.signinQueue.length > 0) {
        const next = fake.signinQueue.shift()
        const step = typeof next === 'function' ? next(sess) : next
        if (step.status === 'pick_channel') sess.channels = step.channels ?? []
        if (step.status === 'connected' && !step.account) {
          const done = finishSigninAccount(sess, step.handle)
          return { ...base, ...step, account: done.account, reconnected: done.reconnected }
        }
        if (step.status === 'wrong_account') {
          const existing = sess.accountId ? s.accounts.find(a => a.id === sess.accountId) : null
          if (existing) { existing.state = 'wrong_account'; existing.posting = false }
          return {
            ...base,
            expected_handle: existing ? existing.handle : step.expected_handle ?? null,
            handle_seen: step.handle_seen ?? 'zz_someone_else',
            ...step
          }
        }
        return { ...base, ...step }
      }
      const done = finishSigninAccount(sess, null)
      return { ...base, status: 'connected', account: done.account, reconnected: done.reconnected }
    }
    if (verb === 'account-signin-pick') {
      const sess = fake.signinSessions[f.session]
      if (!sess) return no('no_session', 'Made-up: no such sign-in session')
      const picked = sess.channels.find(c => c.channel_id === f['channel-id'])
      const done = finishSigninAccount(sess, f.handle || picked?.handle || picked?.title || 'Picked Channel')
      return { ok: true, account: done.account, reconnected: done.reconnected }
    }
    if (verb === 'account-signin-cancel') {
      delete fake.signinSessions[f.session]
      return { ok: true, cancelled: true }
    }
    if (verb === 'account-add') {
      if (!['youtube', 'instagram', 'tiktok'].includes(f.platform)) return no('bad_platform', 'Made-up: bad platform')
      if (!f.handle) return no('no_handle', 'Made-up: no handle')
      const a = fake.account({ platform: f.platform, handle: f.handle, state: 'not_connected', active: true })
      s.accounts.push(a)
      return { ok: true, account: { ...a } }
    }
    if (verb === 'account-connect') return one() ? { ok: true, started: true } : no('no_account', 'Made-up: no such account')
    if (verb === 'account-check') {
      const a = one()
      if (!a) return no('no_account', 'Made-up: no such account')
      a.state = fake.found[a.id] ?? 'connected'
      return { ok: true, state: a.state, handle_seen: a.state === 'wrong_account' ? 'zz_someone_else' : a.handle }
    }
    if (verb === 'account-set') {
      const a = one()
      if (!a) return no('no_account', 'Made-up: no such account')
      if (f.active !== undefined) { a.active = f.active === 'true'; a.state = a.active ? 'connected' : 'paused' }
      if (f.posting !== undefined) a.posting = f.posting === 'true'
      s.bot.posting_on = s.accounts.some(x => x.posting)
      return { ok: true, account: { ...a } }
    }
    if (verb === 'account-remove') {
      if (!one()) return no('no_account', 'Made-up: no such account')
      s.accounts = s.accounts.filter(a => a.id !== f.id)
      return { ok: true }
    }
    if (verb === 'bot-start') { s.bot.running = true; s.bot.pid = 4242; return { ok: true } }
    if (verb === 'bot-stop') { s.bot.running = false; s.bot.pid = null; return { ok: true } }
    if (verb === 'set-llm') {
      if (!['publik', 'claude', 'gemini', 'ollama'].includes(f.engine)) return no('bad_engine', 'Made-up: bad engine')
      s.llm = f.engine
      return { ok: true }
    }
    return no('unknown_verb', 'Made-up: ' + verb)
  }
  const VALID_ENGINES = new Set(['publik', 'claude', 'gemini', 'ollama'])
  const NOT_REACHABLE = new Set(['bot_missing', 'bot_preparing', 'bot_setup_failed', 'bot_broken', 'bot_timeout'])
  let pendingLlm = null
  let engineSeq = 0

  const engine = bot => ({
    ok: true,
    engine: fake.state.llm,
    claude_installed: fake.state.claude_installed,
    has_gemini_key: fake.state.setup.has_gemini_key,
    bot
  })

  const runBotVerb = async (verb, rawArgs) => {
    const call = { verb, args: [...rawArgs] }
    fake.calls.push(call)
    const set = fake.answers[verb]
    if (set === undefined) return bridge(call.verb, call.args)
    return typeof set === 'function' ? await set(flags(call.args), () => bridge(call.verb, call.args)) : set
  }

  const applySetLlm = async (chosen) => {
    if (!VALID_ENGINES.has(chosen)) {
      const bot = no('bad_engine', 'Made-up: bad engine')
      return { ok: false, code: bot.code, error: bot.error, engine: fake.state.llm, claude_installed: fake.state.claude_installed, has_gemini_key: fake.state.setup.has_gemini_key, bot }
    }
    const seq = ++engineSeq
    const bot = await runBotVerb('set-llm', ['--engine', chosen])
    if (seq !== engineSeq) {
      if (bot && bot.ok) return engine(bot)
      if (bot && NOT_REACHABLE.has(bot.code)) return engine(bot)
      return { ok: false, code: bot?.code ?? 'refused', error: bot?.error ?? 'Could not save AI engine.', engine: fake.state.llm, claude_installed: fake.state.claude_installed, has_gemini_key: fake.state.setup.has_gemini_key, bot }
    }
    if (bot && bot.ok) {
      const accepted = typeof bot.engine === 'string' && VALID_ENGINES.has(bot.engine) ? bot.engine : chosen
      fake.state.llm = accepted
      pendingLlm = null
      return engine(bot)
    }
    if (bot && NOT_REACHABLE.has(bot.code)) {
      fake.state.llm = chosen
      pendingLlm = chosen
      return engine(bot)
    }
    return {
      ok: false,
      code: bot?.code ?? 'refused',
      error: bot?.error ?? 'Could not save AI engine.',
      engine: fake.state.llm,
      claude_installed: fake.state.claude_installed,
      has_gemini_key: fake.state.setup.has_gemini_key,
      bot
    }
  }

  const other = async (cmd, args) => {
    // as app/src-tauri/src/bot.rs answers: the local bot with an account, else the remote file, else "connect"
    if (cmd === 'desk_read') {
      if ('desk_read' in fake.answers) return typeof fake.answers.desk_read === 'function' ? fake.answers.desk_read(args) : fake.answers.desk_read
      const s = fake.state
      if (s.bot.installed && s.accounts.length) return { ok: true, source: 'local', status: s.desk ?? { time: new Date().toISOString(), accounts: [] } }
      if (s.remote) return { ok: true, source: 'published', status: s.remote }
      if (s.bot.installed) return { ok: false, error: 'no_accounts', message: 'Connect an account to start.' }
      return { ok: false, error: 'bot_broken', message: 'The bot is not available.' }
    }
    if (cmd === 'check_ollama') return fake.state.ollama ?? { running: true, models: ['made-up-model:latest'] }
    if (cmd === 'publik_status') return { ...fake.state.publik }
    if (cmd === 'ai_engine') return engine(null)
    if (cmd === 'research_status') return { available: true, home: '/tmp/made-up' }
    if (cmd === 'research_tool') return { ok: true, last_run: null, cooldowns: [], suggestions: [] }
    if (cmd in fake.answers) return typeof fake.answers[cmd] === 'function' ? fake.answers[cmd](args) : fake.answers[cmd]
    if (cmd === 'ai_engine_set') return applySetLlm(args.engine)
    if (cmd === 'get_setup_state') return { ...fake.state.setup }
    if (cmd === 'mark_onboarded') { fake.state.setup.onboarded = true; return null }
    if (cmd === 'save_gemini_key') { fake.state.setup.has_gemini_key = true; return null }
    if (cmd === 'list_job_dirs') return []
    return cmd in fake.answers ? (typeof fake.answers[cmd] === 'function' ? fake.answers[cmd](args) : fake.answers[cmd]) : null
  }
  w.isTauri = true
  w.__TAURI_EVENT_PLUGIN_INTERNALS__ = { unregisterListener() {} }
  w.__TAURI_INTERNALS__ = {
    metadata: { currentWindow: { label: 'main' }, currentWebview: { label: 'main', windowLabel: 'main' } },
    transformCallback: () => ++ids,
    unregisterCallback() {},
    convertFileSrc: p => p,
    invoke: async (cmd, args) => {
      if (String(cmd).startsWith('plugin:event')) return ++ids
      if (cmd === 'bot_app') {
        const rawArgs = [...(args.args ?? [])]
        if (args.verb === 'set-llm') {
          const chosen = flags(rawArgs).engine
          const res = await applySetLlm(chosen)
          return res.bot ?? res
        }
        if (pendingLlm !== null) {
          const syncRes = await runBotVerb('set-llm', ['--engine', pendingLlm])
          if (syncRes && syncRes.ok) {
            if (typeof syncRes.engine === 'string' && VALID_ENGINES.has(syncRes.engine)) fake.state.llm = syncRes.engine
            pendingLlm = null
          } else if (args.verb === 'bot-start') {
            return syncRes
          }
        }
        return runBotVerb(args.verb, rawArgs)
      }
      fake.other.push({ cmd, args })
      return other(cmd, args)
    }
  }
  return fake
}
