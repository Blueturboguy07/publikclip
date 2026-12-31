/**
 * Real-bot desktop bridge for wire tests.
 *
 * Answers Tauri `bot_app` (and `desk_read`, `ai_engine`, `ai_engine_set`, `appeal_open_file`)
 * by running the real bot CLI (`python -m autoclip app ...`) against a fresh temporary home
 * folder after enforcing the exact allow list and argument checks from `app/src-tauri/src/bot.rs`.
 */
import { spawn } from 'node:child_process'
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  realpathSync,
  rmSync,
  statSync,
  writeFileSync
} from 'node:fs'
import { homedir, tmpdir } from 'node:os'
import path from 'node:path'
import { setImmediate } from 'node:timers/promises'
import { fileURLToPath } from 'node:url'

const THIS_DIR = path.dirname(fileURLToPath(import.meta.url))
export const APP_DIR = path.resolve(THIS_DIR, '../..')
export const REPO_ROOT = path.resolve(APP_DIR, '..')
export const BOT_RS_PATH = path.join(APP_DIR, 'src-tauri/src/bot.rs')
const REAL_HOME = homedir()

const PLATFORMS = new Set(['youtube', 'instagram', 'tiktok'])
const ENGINES = new Set(['publik', 'claude', 'gemini', 'ollama'])
const CLIP_ACTIONS = new Set(['approve', 'hold', 'drop', 'retry', 'post_next', 'undo_drop', 'use_edit'])
const CAMPAIGN_ACTIONS = new Set(['work', 'skip'])
const APPEAL_MODES = new Set(['auto', 'ask', 'off'])
const PROFIT_PROFILES = new Set(['max', 'steady', 'bold', 'wins'])
const APPEAL_ABOUT_MAX_CHARS = 240
const MAX_BOT_PROCS = 2

export function resolveBotDir(): string {
  const fromEnv = process.env.PUBLIKCLIP_BOT_DIR?.trim()
  if (fromEnv) {
    const abs = path.resolve(fromEnv)
    if (existsSync(path.join(abs, 'src', 'autoclip'))) return abs
    if (existsSync(path.join(abs, 'autoclip', 'src', 'autoclip'))) {
      return path.join(abs, 'autoclip')
    }
    throw new Error(`PUBLIKCLIP_BOT_DIR does not contain src/autoclip: ${abs}`)
  }
  const bundled = path.join(REPO_ROOT, 'autoclip')
  if (existsSync(path.join(bundled, 'src', 'autoclip'))) return bundled
  throw new Error(`Default bot folder does not contain src/autoclip: ${bundled}`)
}

export function resolveBotPython(): string {
  const fromEnv = process.env.PUBLIKCLIP_BOT_PYTHON?.trim()
  if (fromEnv && existsSync(fromEnv)) return fromEnv
  const own = path.join(REPO_ROOT, 'autoclip', '.venv', ...(process.platform === 'win32' ? ['Scripts', 'python.exe'] : ['bin', 'python']))
  if (existsSync(own)) return own
  return 'python3'
}

export interface RsFlagSpec {
  name: string
  required: boolean
}

export interface RsAllowList {
  verbs: Record<string, RsFlagSpec[]>
  switches: Set<string>
  signinPickChannelExempt: boolean
}

/**
 * Parse `flags_of` and `is_switch` directly from `app/src-tauri/src/bot.rs`
 * so any edit to `bot.rs` is immediately enforced by these wire tests.
 */
export function parseBotRsAllowList(botRsPath = BOT_RS_PATH): RsAllowList {
  const src = readFileSync(botRsPath, 'utf8').replace(/\r\n?/g, '\n')
  const fm = src.match(/fn flags_of\(verb: &str\)[\s\S]*?match verb \{([\s\S]*?)\n\s*_ => return None,/)
  if (!fm) throw new Error(`Could not locate flags_of in ${botRsPath}`)
  const verbs: Record<string, RsFlagSpec[]> = {}
  const armRe = /((?:"[^"]+"\s*(?:\|\s*)?)+)=>\s*&\[([\s\S]*?)\]/g
  let m: RegExpExecArray | null
  while ((m = armRe.exec(fm[1])) !== null) {
    const names = [...m[1].matchAll(/"([^"]+)"/g)].map((x) => x[1])
    const flags: RsFlagSpec[] = [...m[2].matchAll(/\("([^"]+)",\s*(true|false)\)/g)].map((x) => ({
      name: x[1],
      required: x[2] === 'true'
    }))
    for (const v of names) verbs[v] = flags
  }
  const sm = src.match(/fn is_switch\(flag: &str\) -> bool \{([\s\S]*?)\n\}/)
  const switches = new Set<string>(sm ? [...sm[1].matchAll(/"([^"]+)"/g)].map((x) => x[1]) : [])
  const signinPickChannelExempt = /verb\s*!=\s*"account-signin-pick"\s*&&\s*found\.contains_key\("--channel-id"\)/.test(src)
  return { verbs, switches, signinPickChannelExempt }
}

function isControl(ch: string): boolean {
  const cp = ch.codePointAt(0) ?? 0
  return cp <= 0x1f || (cp >= 0x7f && cp <= 0x9f)
}

function isAlnum(ch: string): boolean {
  return /[\p{L}\p{N}]/u.test(ch)
}

function isAsciiAlnum(ch: string): boolean {
  return /^[A-Za-z0-9]$/.test(ch)
}

function idOk(id: string): boolean {
  if (!id || id.length > 200 || id.startsWith('-')) return false
  const chars = [...id]
  if (!chars.some((c) => c !== '.')) return false
  return chars.every((c) => isAlnum(c) || '._:-@'.includes(c))
}

function handleOk(handle: string): boolean {
  const h = handle.startsWith('@') ? handle.slice(1) : handle
  const chars = [...h]
  if (chars.length === 0 || chars.length > 64 || h.startsWith('-')) return false
  return chars.every((c) => isAlnum(c) || '._-'.includes(c))
}

function channelIdOk(id: string): boolean {
  return id.length === 24 && id.startsWith('UC') && [...id].every((c) => isAsciiAlnum(c) || c === '_' || c === '-')
}

function aboutOk(text: string): boolean {
  const chars = [...text]
  return chars.length <= APPEAL_ABOUT_MAX_CHARS && !text.startsWith('-') && !chars.some(isControl)
}

function textOk(text: string, maxChars: number, multiline: boolean): boolean {
  const chars = [...text]
  return (
    chars.length <= maxChars &&
    !chars.some((c) => isControl(c) && !(multiline && (c === '\n' || c === '\r')))
  )
}

function pathOk(value: string): boolean {
  const chars = [...value]
  return chars.length > 0 && chars.length <= 4096 && !chars.some(isControl)
}

function hoursOk(value: string): boolean {
  if (!value || value.length > 15 || value.startsWith('-')) return false
  return [...value].every((c) => /^[0-9:\- ]$/.test(c))
}

function numberOk(value: string): boolean {
  if (!value || value.length > 16) return false
  const chars = [...value]
  if (!chars.every((c) => /^[0-9.\-]$/.test(c))) return false
  if (!chars.some((c) => /^[0-9]$/.test(c))) return false
  if (chars.filter((c) => c === '.').length > 1) return false
  if (chars.slice(1).includes('-')) return false
  return true
}

function rowOk(value: string): boolean {
  return value.length >= 1 && value.length <= 6 && /^[0-9]+$/.test(value) && Number(value) >= 1
}

function sourceUrlOk(value: string): boolean {
  if (!value || [...value].length > 2048 || value.startsWith('-') || /[\x00-\x1f\x7f]/.test(value)) return false
  if (value.startsWith('https://') || value.startsWith('http://')) {
    const rest = value.startsWith('https://') ? value.slice(8) : value.slice(7)
    return rest.length > 0 && !rest.startsWith('/') && !/\s/.test(value)
  }
  if (value.startsWith('file://')) return value.length > 7
  const winDrive = value.length >= 3 && /^[A-Za-z]$/.test(value[0]) && value[1] === ':' && (value[2] === '\\' || value[2] === '/')
  return value.startsWith('/') || value.startsWith('~/') || value.startsWith('\\\\') || winDrive
}

function valueOk(verb: string, flag: string, value: string): boolean {
  switch (flag) {
    case '--platform':
      return PLATFORMS.has(value)
    case '--handle':
      return handleOk(value)
    case '--channel-id':
      return channelIdOk(value)
    case '--id':
    case '--account':
    case '--session':
    case '--clip':
    case '--campaign':
    case '--campaign-id':
    case '--replace':
      return idOk(value)
    case '--revision':
      return /^[0-9a-f]{64}$/.test(value)
    case '--row':
      return verb === 'campaign-brief-approve' ? rowOk(value) : false
    case '--url':
      if (verb === 'source-check' || verb === 'source-add' || verb === 'source-remove') return sourceUrlOk(value)
      return value.startsWith('https://') && textOk(value, 2048, false)
    case '--file':
      return pathOk(value)
    case '--render-sha256':
      return /^[0-9a-f]{64}$/.test(value)
    case '--draft-revision':
      return value.length >= 1 && value.length <= 9 && /^[0-9]+$/.test(value)
    case '--active':
    case '--posting':
    case '--enabled':
    case '--hold-new-clips':
      return value === 'true' || value === 'false'
    case '--engine':
      return ENGINES.has(value)
    case '--action':
      return verb === 'clip-set' ? CLIP_ACTIONS.has(value) : CAMPAIGN_ACTIONS.has(value)
    case '--mode':
      return APPEAL_MODES.has(value)
    case '--about':
      return aboutOk(value)
    case '--profile':
      return PROFIT_PROFILES.has(value)
    case '--title':
      return verb === 'clip-queue' ? textOk(value, 160, false) : textOk(value, 200, false)
    case '--caption':
      return textOk(value, 5000, true)
    case '--text':
      return textOk(value, 2000, true)
    case '--reason':
      return textOk(value, 240, false)
    case '--posting-hours':
      return hoursOk(value)
    case '--paid-per-day':
    case '--min-gap-minutes':
    case '--disk-cap-gb':
    case '--limit':
      return numberOk(value)
    case '--confirm':
      return textOk(value, 32, false)
    default:
      return false
  }
}

export type CheckedResult =
  | { ok: true; found: Map<string, string>; encoded: string[] }
  | { ok: false; code: 'bad_input'; error: string; why: string }

/**
 * Exact TypeScript mirror of `checked()` + `encode_args()` in `app/src-tauri/src/bot.rs`.
 */
export function desktopCheckBotCall(
  verb: string,
  args: string[],
  allowList: RsAllowList = parseBotRsAllowList()
): CheckedResult {
  const bad = (why: string): CheckedResult => ({
    ok: false,
    code: 'bad_input',
    error: `That ${why} is not valid.`,
    why
  })
  const flags = allowList.verbs[verb]
  if (!flags) return bad('action')
  const found = new Map<string, string>()
  let i = 0
  while (i < args.length) {
    const flag = args[i++]
    if (!flags.some((f) => f.name === flag)) return bad('option')
    let value = ''
    if (!allowList.switches.has(flag)) {
      if (i >= args.length) return bad('value')
      value = args[i++]
      if (!valueOk(verb, flag, value)) return bad('value')
    }
    if (found.has(flag)) return bad('option')
    found.set(flag, value)
  }
  if (flags.some((f) => f.required && !found.has(f.name))) return bad('request')
  // Mirrors bot.rs UX75 check directly from bot.rs source:
  const exempt = allowList.signinPickChannelExempt && verb === 'account-signin-pick'
  if (!exempt && found.has('--channel-id') && found.get('--platform') !== 'youtube') {
    return bad('channel id')
  }
  if (['appeals-settings-set', 'profit-set', 'limits-set'].includes(verb) && found.size === 0) {
    return bad('request')
  }
  if (verb === 'caption-set') {
    const hasClear = found.has('--clear')
    const hasTitle = found.has('--title')
    const hasCaption = found.has('--caption')
    if (hasClear && (hasTitle || hasCaption)) return bad('request')
    if (!hasClear && !(hasTitle && hasCaption)) return bad('request')
  }
  if (verb === 'account-set' && !found.has('--active') && !found.has('--posting')) {
    return bad('request')
  }
  if (verb === 'clip-set' && found.has('--account') && found.get('--action') !== 'post_next') {
    return bad('request')
  }
  if (verb === 'limits-set') {
    const ph = found.get('--posting-hours')
    if (ph !== undefined) {
      const norm = ph.replace(/\s+/g, '')
      const parts = norm.split('-')
      if (parts.length !== 2 || parts[0] === parts[1]) return bad('posting hours')
    }
  }
  // Mirrors encode_args() in bot.rs (BTreeMap iterates keys in lexicographic order)
  const encoded: string[] = []
  for (const flag of [...found.keys()].sort()) {
    const value = found.get(flag) ?? ''
    if (allowList.switches.has(flag)) {
      encoded.push(flag)
    } else if (value.startsWith('-')) {
      encoded.push(`${flag}=${value}`)
    } else {
      encoded.push(flag, value)
    }
  }
  return { ok: true, found, encoded }
}

/**
 * Mirrors `json_line()` in `app/src-tauri/src/bot.rs`: finds the first line that is a JSON object.
 */
export function desktopParseBotOutput(stdout: string): Record<string, unknown> {
  for (const rawLine of stdout.split(/\r?\n/)) {
    const line = rawLine.trim()
    if (!line.startsWith('{')) continue
    try {
      const parsed = JSON.parse(line)
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        return parsed as Record<string, unknown>
      }
    } catch {
      // ignore non-JSON lines, matching bot.rs
    }
  }
  return { ok: false, code: 'bot_broken', error: 'The bot gave no answer.' }
}

// Semaphore capping concurrent bot subprocesses at MAX_BOT_PROCS (2).
let activeProcs = 0
const waiters: Array<() => void> = []

async function withBotSlot<T>(fn: () => Promise<T>): Promise<T> {
  if (activeProcs >= MAX_BOT_PROCS) {
    await new Promise<void>((resolve) => waiters.push(resolve))
  }
  activeProcs++
  try {
    return await fn()
  } finally {
    activeProcs--
    const next = waiters.shift()
    if (next) next()
  }
}

export interface TempBotHomes {
  root: string
  autoclipHome: string
  publikclipHome: string
  fakeHome: string
  settingsFile: string
  cleanup: () => void
}

export function createTempBotHomes(prefix = 'publikclip-wire-'): TempBotHomes {
  const root = mkdtempSync(path.join(tmpdir(), prefix))
  const autoclipHome = path.join(root, 'autoclip-home')
  const publikclipHome = path.join(root, 'publikclip-home')
  const fakeHome = path.join(root, 'home')
  mkdirSync(autoclipHome, { recursive: true })
  mkdirSync(publikclipHome, { recursive: true })
  mkdirSync(fakeHome, { recursive: true })
  return {
    root,
    autoclipHome,
    publikclipHome,
    fakeHome,
    settingsFile: path.join(publikclipHome, 'app-settings.json'),
    cleanup: () => {
      try {
        rmSync(root, { recursive: true, force: true })
      } catch {
        // best-effort cleanup
      }
    }
  }
}

export function botEnv(homes: TempBotHomes, botDir = resolveBotDir()): NodeJS.ProcessEnv {
  return {
    ...process.env,
    PYTHONPATH: path.join(botDir, 'src'),
    PYTHONDONTWRITEBYTECODE: '1',
    PYTHONUTF8: '1',
    AUTOCLIP_HOME: homes.autoclipHome,
    PUBLIKCLIP_HOME: homes.publikclipHome,
    HOME: homes.fakeHome,
    AUTOCLIP_NO_SYNC: '1',
    TZ: 'UTC'
  }
}

export interface RawBotRun {
  exitCode: number | null
  stdout: string
  stderr: string
  json: Record<string, unknown>
}

/**
 * Spawn a brand-new `python -m autoclip app <verb> ...` process directly (no desktop checks).
 * Used to verify persisted state in a fresh process after each UI action.
 */
export async function askBot(
  homes: TempBotHomes,
  verb: string,
  args: string[] = [],
  opts: { botDir?: string; timeoutMs?: number } = {}
): Promise<RawBotRun> {
  const botDir = opts.botDir ?? resolveBotDir()
  const py = resolveBotPython()
  const timeoutMs = opts.timeoutMs ?? 25_000

  return withBotSlot(
    () =>
      new Promise<RawBotRun>((resolve, reject) => {
        const child = spawn(py, ['-m', 'autoclip', 'app', verb, ...args], {
          env: botEnv(homes, botDir),
          stdio: ['ignore', 'pipe', 'pipe']
        })
        let stdout = ''
        let stderr = ''
        let done = false
        const timer = setTimeout(() => {
          if (done) return
          done = true
          child.kill('SIGKILL')
          resolve({
            exitCode: null,
            stdout,
            stderr,
            json: { ok: false, code: 'bot_timeout', error: 'The bot did not answer in time.' }
          })
        }, timeoutMs)
        child.stdout.setEncoding('utf8')
        child.stderr.setEncoding('utf8')
        child.stdout.on('data', (d) => {
          stdout += d
        })
        child.stderr.on('data', (d) => {
          stderr += d
        })
        child.on('error', (err) => {
          if (done) return
          done = true
          clearTimeout(timer)
          reject(err)
        })
        child.on('close', (code) => {
          if (done) return
          done = true
          clearTimeout(timer)
          resolve({
            exitCode: code,
            stdout,
            stderr,
            json: desktopParseBotOutput(stdout)
          })
        })
      })
  )
}

export interface RecordedBotCall {
  verb: string
  args: string[]
  encoded: string[] | null
  intercepted: boolean
  answer: Record<string, unknown>
}

export interface RealBridgeHandle {
  calls: RecordedBotCall[]
  other: Array<{ cmd: string; args: unknown }>
  of: (verb: string) => RecordedBotCall[]
  waitForIdle: () => Promise<void>
  homes: TempBotHomes
}

/**
 * Verbs that would open a sign-in browser window, spawn a background daemon, or publish live
 * to an external site. Checked through `bot.rs` allow list + argument validation, recorded
 * with exact arguments, and answered safely without network or browser.
 */
function shouldInterceptSideEffect(verb: string, found: Map<string, string>): boolean {
  if (
    verb === 'account-connect' ||
    verb === 'account-signin-start' ||
    verb === 'account-signin-status' ||
    verb === 'account-signin-pick' ||
    verb === 'account-signin-cancel' ||
    verb === 'browser-install' ||
    verb === 'bot-start' ||
    verb === 'appeal-send'
  ) {
    return true
  }
  if (verb === 'post-now' && !found.has('--dry-run')) return true
  if (verb === 'adlabel-fix' && !found.has('--dry-run')) return true
  return false
}

function safeInterceptedAnswer(verb: string, found: Map<string, string>): Record<string, unknown> {
  switch (verb) {
    case 'account-connect':
      return { ok: true, started: true }
    case 'account-signin-start':
      return {
        ok: true,
        session_id: 'wire-signin-session-1',
        platform: found.get('--platform') ?? 'youtube',
        account_id: found.get('--id') ?? null,
        state: 'waiting_for_login',
        opened_window: true,
        message: 'Sign in in the browser window.'
      }
    case 'account-signin-status':
      return {
        ok: true,
        session_id: found.get('--session') ?? 'wire-signin-session-1',
        platform: 'youtube',
        account_id: null,
        state: 'waiting_for_login',
        message: 'Waiting for sign-in.',
        account: null,
        channels: []
      }
    case 'account-signin-pick':
      return { ok: true, account: null }
    case 'account-signin-cancel':
      return { ok: true, cancelled: true }
    case 'browser-install':
      return { ok: true, ready: true }
    case 'bot-start':
      return { ok: true, running: true, pid: 99999, already_running: false }
    case 'appeal-send':
      return {
        ok: true,
        state: 'sent',
        appeal: {
          submission_id: found.get('--id') ?? '',
          state: 'sent'
        }
      }
    case 'post-now':
      return {
        ok: true,
        clip_id: found.get('--clip') ?? '',
        account_id: found.get('--account') ?? '',
        action: 'posted',
        dry_run: false,
        post_id: 999,
        url: 'https://example.invalid/wire-dry-post',
        result: { action: 'posted', intercepted: true }
      }
    case 'adlabel-fix':
      return {
        ok: true,
        started: true,
        running: false,
        pid: null,
        limit: Number(found.get('--limit') ?? 10),
        dry_run: false
      }
    default:
      return { ok: true }
  }
}

export interface InstallRealBridgeOptions {
  homes: TempBotHomes
  botDir?: string
  allowList?: RsAllowList
  /** Optional custom non-bot Tauri IPC overrides (e.g. get_edit_context, render_clip for ClipEditor). */
  extraCommands?: Record<string, (args: Record<string, unknown>) => unknown | Promise<unknown>>
  transformBotAnswer?: (verb: string, ans: Record<string, unknown>) => Record<string, unknown>
  onBotApp?: (verb: string, args: string[], found: Map<string, string>) => Record<string, unknown> | null | Promise<Record<string, unknown> | null>
}

/**
 * Install a Tauri `window.__TAURI_INTERNALS__` bridge backed by the real bot CLI and
 * real `bot.rs` desktop checks.
 */
export function installRealBotBridge(win: Window, opts: InstallRealBridgeOptions): RealBridgeHandle {
  const { homes } = opts
  const botDir = opts.botDir ?? resolveBotDir()
  const allowList = opts.allowList ?? parseBotRsAllowList()
  const calls: RecordedBotCall[] = []
  const other: Array<{ cmd: string; args: unknown }> = []
  const pending = new Set<Promise<unknown>>()

  const readEngine = (): string => {
    try {
      const parsed = JSON.parse(readFileSync(homes.settingsFile, 'utf8'))
      if (typeof parsed?.ai_engine === 'string' && ENGINES.has(parsed.ai_engine)) {
        return parsed.ai_engine
      }
    } catch {
      // default below
    }
    return 'publik'
  }

  const writeEngine = (engine: string): void => {
    mkdirSync(path.dirname(homes.settingsFile), { recursive: true })
    let cur: Record<string, unknown> = {}
    try {
      cur = JSON.parse(readFileSync(homes.settingsFile, 'utf8'))
    } catch {
      cur = {}
    }
    cur.ai_engine = engine
    writeFileSync(homes.settingsFile, JSON.stringify(cur, null, 2))
  }

  const runBotApp = async (verb: string, args: string[]): Promise<Record<string, unknown>> => {
    const check = desktopCheckBotCall(verb, args, allowList)
    if (!check.ok) {
      const ans = { ok: false, code: check.code, error: check.error }
      calls.push({ verb, args: [...args], encoded: null, intercepted: false, answer: ans })
      return ans
    }
    if (opts.onBotApp) {
      const overridden = await opts.onBotApp(verb, args, check.found)
      if (overridden) {
        calls.push({ verb, args: [...args], encoded: check.encoded, intercepted: true, answer: overridden })
        return overridden
      }
    }
    if (shouldInterceptSideEffect(verb, check.found)) {
      const ans = safeInterceptedAnswer(verb, check.found)
      calls.push({ verb, args: [...args], encoded: check.encoded, intercepted: true, answer: ans })
      return ans
    }
    const res = await askBot(homes, verb, check.encoded, { botDir })
    const finalAns = opts.transformBotAnswer ? opts.transformBotAnswer(verb, res.json) : res.json
    calls.push({ verb, args: [...args], encoded: check.encoded, intercepted: false, answer: finalAns })
    return finalAns
  }

  const invoke = async (cmd: string, rawArgs: Record<string, unknown> = {}): Promise<unknown> => {
    if (opts.extraCommands && cmd in opts.extraCommands) {
      other.push({ cmd, args: rawArgs })
      return await opts.extraCommands[cmd](rawArgs)
    }

    if (cmd === 'bot_app') {
      const verb = String(rawArgs.verb ?? '')
      const args = Array.isArray(rawArgs.args) ? rawArgs.args.map(String) : []
      return await runBotApp(verb, args)
    }

    other.push({ cmd, args: rawArgs })

    if (cmd === 'connect_local') {
      const req = (rawArgs.request ?? {}) as Record<string, unknown>
      const kind = String(req.kind ?? '')
      const session = String(req.session ?? '')
      const sessionOk = session.length === 36 && /^[0-9a-f-]+$/i.test(session)
      const idOk = (v: unknown) => typeof v === 'string' && v.length > 0 && v.length <= 128 && /^[A-Za-z0-9._:@-]+$/.test(v) && !v.startsWith('-')
      const platforms = new Set(['youtube', 'instagram', 'tiktok'])
      const markets = new Set(['clipster', 'vyro', 'promote', 'shoot', 'contentrewards'])
      if (kind === 'sign_in') {
        const target = String(req.target ?? '')
        const social = platforms.has(target)
        const manual = Boolean(req.manual)
        if (!(social || markets.has(target)) || !sessionOk
          || (req.accountId !== undefined && (!social || !idOk(req.accountId)))
          || (manual && (req.login !== undefined || req.password !== undefined))
          || (!manual && (typeof req.login !== 'string' || !req.login))) {
          return { ok: false, code: 'bad_input', error: 'Check the sign-in fields and try again.' }
        }
        return { ok: true, session, intercepted: true }
      }
      return { ok: true, intercepted: true }
    }

    if (cmd === 'desk_read') {
      const st = await askBot(homes, 'status', [], { botDir })
      const desk = st.json.ok ? (st.json.desk ?? null) : null
      return desk ? { ok: true, source: 'local', status: desk, mtime: Date.now() } : { ok: false, reason: 'no_desk' }
    }

    if (cmd === 'ai_engine') {
      return {
        ok: true,
        engine: readEngine(),
        claude_installed: true,
        has_gemini_key: true,
        bot: null
      }
    }

    if (cmd === 'ai_engine_set') {
      const engine = String(rawArgs.engine ?? '')
      if (!ENGINES.has(engine)) {
        return { ok: false, code: 'bad_input', error: 'That engine is not valid.' }
      }
      writeEngine(engine)
      const botRes = await runBotApp('set-llm', ['--engine', engine])
      return {
        ok: true,
        engine,
        claude_installed: true,
        has_gemini_key: true,
        bot: botRes
      }
    }

    if (cmd === 'appeal_open_file') {
      const rawPath = String(rawArgs.path ?? '').trim()
      if (!rawPath || rawPath.includes('\0')) {
        return { ok: false, code: 'bad_input', error: 'That file path is not valid.' }
      }
      const rootDir = path.join(homes.autoclipHome, 'appeals')
      if (!existsSync(rootDir)) {
        return { ok: false, code: 'not_found', error: 'No appeals folder exists on this computer yet.' }
      }
      if (!existsSync(rawPath)) {
        return { ok: false, code: 'not_found', error: 'That evidence file could not be found.' }
      }
      const canonRoot = realpathSync(rootDir)
      const canonFile = realpathSync(rawPath)
      if (!statSync(canonFile).isFile()) {
        return { ok: false, code: 'bad_input', error: 'Select an evidence file.' }
      }
      if (canonFile === canonRoot || !canonFile.startsWith(canonRoot + path.sep)) {
        return { ok: false, code: 'bad_input', error: 'Only files inside the appeals evidence folder can be opened.' }
      }
      const ext = path.extname(canonFile).slice(1).toLowerCase()
      const allowedExt = new Set(['pdf', 'png', 'jpg', 'jpeg', 'webp', 'gif', 'bmp', 'heic', 'mp4', 'mov', 'webm', 'mkv', 'm4v'])
      if (!allowedExt.has(ext)) {
        return { ok: false, code: 'bad_input', error: 'Only pictures, videos and PDFs can be opened.' }
      }
      return { ok: true }
    }

    if (cmd === 'get_setup_state') {
      return { has_gemini_key: true, onboarded: true, engine: readEngine() }
    }
    if (cmd === 'publik_status') {
      return { signed_in: true, balance_micros: 5_000_000, api_url: 'https://publik.example' }
    }
    if (cmd === 'check_update') {
      return { available: false, version: '0.3.0', notes: null, url: null }
    }
    if (cmd === 'list_job_dirs' || cmd === 'list_library') return []
    if (cmd === 'research_availability') return { available: false, reason: 'offline wire test', home: homes.autoclipHome }
    if (cmd === 'research_status') return { ok: true, last_run: null, cooldowns: [], suggestions: [] }
    if (cmd === 'marketplace_connections') return { ok: true, connections: [] }
    if (cmd === 'marketplace_campaigns') return { ok: true, campaigns: [] }
    if (cmd === 'business_context_tool') return { ok: true, items: [], count: 0 }
    if (cmd === 'plugin:event|listen') return 1
    if (cmd === 'plugin:event|unlisten') return null
    if (cmd === 'plugin:opener|open_url' || cmd === 'plugin:opener|open_path') return null
    if (cmd === 'quit_now') return null
    return null
  }

  let cbId = 0
  const wRec = win as unknown as Record<string, unknown>
  wRec.isTauri = true
  wRec.__TAURI_EVENT_PLUGIN_INTERNALS__ = { unregisterListener: () => {} }
  wRec.__TAURI_INTERNALS__ = {
    metadata: { currentWindow: { label: 'main' }, currentWebview: { label: 'main', windowLabel: 'main' } },
    invoke(cmd: string, rawArgs?: Record<string, unknown>) {
      const call = invoke(cmd, rawArgs)
      pending.add(call)
      const forget = () => pending.delete(call)
      void call.then(forget, forget)
      return call
    },
    convertFileSrc: (p: string) => `asset://${p}`,
    transformCallback: () => ++cbId,
    unregisterCallback: () => {}
  }

  return {
    calls,
    other,
    of: (verb: string) => calls.filter((c) => c.verb === verb),
    async waitForIdle() {
      do {
        await Promise.allSettled(pending)
        // Let app continuations consume replies and enqueue follow-up calls.
        await setImmediate()
      } while (pending.size > 0)
    },
    homes
  }
}

export interface RealHomeSnapshot {
  entries: Record<string, { exists: boolean; mtimeMs: number | null; children: string[] }>
}

/**
 * Snapshot the owner's real home folders (`~/.autoclip`, `~/.publikclip`) so tests can
 * verify nothing ever touched the real home folder.
 */
export function snapshotRealHome(): RealHomeSnapshot {
  const targets = [
    path.join(REAL_HOME, '.autoclip'),
    path.join(REAL_HOME, '.publikclip')
  ]
  const entries: RealHomeSnapshot['entries'] = {}
  for (const t of targets) {
    if (!existsSync(t)) {
      entries[t] = { exists: false, mtimeMs: null, children: [] }
    } else {
      const st = statSync(t)
      const children = st.isDirectory() ? readdirSync(t).sort() : []
      entries[t] = { exists: true, mtimeMs: st.mtimeMs, children }
    }
  }
  return { entries }
}

export function assertRealHomeUntouched(before: RealHomeSnapshot): void {
  const after = snapshotRealHome()
  const b = JSON.stringify(before)
  const a = JSON.stringify(after)
  if (b !== a) {
    throw new Error(`Real home folder changed during wire test!\nBefore: ${b}\nAfter:  ${a}`)
  }
}
