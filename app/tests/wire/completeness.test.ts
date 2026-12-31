/**
 * Rule 4: Wire completeness test.
 *
 * Collects every `bot_app` command name and argument flag from three real sources:
 *   1. Frontend TypeScript code (`app/src/**`)
 *   2. Desktop Tauri allow list (`app/src-tauri/src/bot.rs`)
 *   3. Real bot CLI parser (`python -m autoclip` via `PUBLIKCLIP_BOT_DIR` or bundled `autoclip/`)
 *
 * Lists and checks BOTH directions. Any new unknown verb, renamed argument, switch/value
 * mismatch, or desktop validation failure fails this test immediately.
 */
import { execFileSync } from 'node:child_process'
import { readdirSync, readFileSync, statSync } from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'
import {
  APP_DIR,
  askBot,
  assertRealHomeUntouched,
  createTempBotHomes,
  desktopCheckBotCall,
  parseBotRsAllowList,
  resolveBotDir,
  resolveBotPython,
  snapshotRealHome
} from './desktop-bridge'

interface BotParserFlag {
  required: boolean
  is_bool: boolean
}
type BotParserMap = Record<string, Record<string, BotParserFlag>>

export function inspectRealBotParser(): BotParserMap {
  const botDir = resolveBotDir()
  const py = resolveBotPython()
  const script = [
    'import json',
    'from autoclip.appbridge import _build_app_parser',
    'p = _build_app_parser()',
    'out = {}',
    'for a in p._actions:',
    '    if hasattr(a, "choices") and isinstance(a.choices, dict):',
    '        for verb, sp in a.choices.items():',
    '            flags = {}',
    '            for fa in sp._actions:',
    '                for opt in fa.option_strings:',
    '                    flags[opt] = {',
    '                        "required": bool(getattr(fa, "required", False)),',
    '                        "is_bool": fa.__class__.__name__ in ("_StoreTrueAction", "_StoreFalseAction"),',
    '                    }',
    '            out[verb] = flags',
    'print(json.dumps(out, sort_keys=True))'
  ].join('\n')
  const stdout = execFileSync(py, ['-c', script], {
    env: {
      ...process.env,
      PYTHONPATH: path.join(botDir, 'src'),
      PYTHONDONTWRITEBYTECODE: '1',
      PYTHONUTF8: '1'
    },
    encoding: 'utf8',
    timeout: 20_000
  })
  return JSON.parse(stdout.trim()) as BotParserMap
}

function walkTsFiles(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    const full = path.join(dir, name)
    const st = statSync(full)
    if (st.isDirectory()) walkTsFiles(full, out)
    else if (/\.(ts|tsx)$/.test(name)) out.push(full)
  }
  return out
}

function balancedSlice(src: string, openParenEnd: number): string {
  let idx = openParenEnd
  let depth = 1
  while (idx < src.length && depth > 0) {
    const ch = src[idx++]
    if (ch === '(') depth++
    else if (ch === ')') depth--
  }
  return src.slice(openParenEnd, idx)
}

/**
 * Find the enclosing function/method body starting at the nearest `async ` / `function ` / `export `
 * boundary before `pos`, stopping at `endPos`, so flags from neighboring functions never bleed in.
 */
function enclosingBodyUpTo(src: string, pos: number, endPos: number): string {
  const before = src.slice(0, pos)
  const boundaryRe = /\n[ \t]*(?:export\s+)?(?:async\s+)?(?:function\s+\w+|\w+\s*\([^)]*\)\s*\{)/g
  let start = Math.max(0, pos - 400)
  let m: RegExpExecArray | null
  while ((m = boundaryRe.exec(before)) !== null) {
    start = m.index
  }
  return src.slice(start, endPos)
}

/**
 * Extract every `bot_app` verb and every `--flag` the frontend TypeScript code can send.
 */
export function extractFrontendBotCalls(): Record<string, Set<string>> {
  const srcRoot = path.join(APP_DIR, 'src')
  const calls: Record<string, Set<string>> = {}
  const add = (verb: string, flags: string[]) => {
    if (!calls[verb]) calls[verb] = new Set<string>()
    for (const f of flags) calls[verb].add(f)
  }

  for (const file of walkTsFiles(srcRoot)) {
    const text = readFileSync(file, 'utf8').replace(/\r\n?/g, '\n')

    // 1. In api.ts: `call<...>('verb', ...)` and `reviewGesture<...>(event, 'verb', ...)` inside `export const bot = { ... }`
    if (file.endsWith(path.join('src', 'api.ts'))) {
      const botBlock = text.match(/export const bot = \{([\s\S]*?)\n\}\n/)
      if (botBlock) {
        const body = botBlock[1]
        const re = /\bcall(?:<[^()]*>)?\(\s*'([a-z][a-z0-9-]*)'/g
        let m: RegExpExecArray | null
        while ((m = re.exec(body)) !== null) {
          const verb = m[1]
          const slice = balancedSlice(body, m.index + m[0].length)
          const flags = [...slice.matchAll(/'(--[a-z0-9-]+)'/g)].map((x) => x[1])
          add(verb, flags)
        }
        const hasReviewWrapper = /function\s+reviewGesture\b[\s\S]*?invoke(?:<[^()]*>)?\(\s*'bot_review_gesture'\s*,\s*\{\s*verb\s*,\s*args\s*\}/.test(text)
        if (hasReviewWrapper) {
          const rgRe = /\breviewGesture(?:<[^()]*>)?\(\s*[^,()'"]+\s*,\s*'([a-z][a-z0-9-]*)'/g
          let rm: RegExpExecArray | null
          while ((rm = rgRe.exec(body)) !== null) {
            const verb = rm[1]
            const slice = balancedSlice(body, rm.index + rm[0].length)
            const flags = [...slice.matchAll(/'(--[a-z0-9-]+)'/g)].map((x) => x[1])
            add(verb, flags)
          }
        }
      }
    }

    // 1b. File-local wrappers that forward `(verb, args)` directly to `invoke('bot_app', { verb, args })` (e.g. `fixed` in ConnectSetup.tsx)
    const wrapperNames = new Set<string>()
    const fnWrapperRe = /function\s+([a-zA-Z_$][\w$]*)(?:<[^()]*>)?\(\s*verb\s*:\s*string\b[^)]*\)[^{]*\{[\s\S]*?invoke(?:<[^()]*>)?\(\s*'bot_app'\s*,\s*\{\s*verb\s*,\s*args\s*\}/g
    let wm: RegExpExecArray | null
    while ((wm = fnWrapperRe.exec(text)) !== null) {
      wrapperNames.add(wm[1])
    }
    for (const wrapper of wrapperNames) {
      const wRe = new RegExp(`\\b${wrapper}(?:<[^()]*>)?\\(\\s*'([a-z][a-z0-9-]*)'`, 'g')
      let cm: RegExpExecArray | null
      while ((cm = wRe.exec(text)) !== null) {
        const verb = cm[1]
        const slice = balancedSlice(text, cm.index + cm[0].length)
        const flags = [...slice.matchAll(/'(--[a-z0-9-]+)'/g)].map((x) => x[1])
        add(verb, flags)
      }
    }

    // 2. Direct `invoke<...>('bot_app', { verb: '...', args... })` anywhere in app/src
    const invRe = /invoke(?:<[^()]*>)?\(\s*'bot_app'\s*,\s*\{([^}]*)\}/g
    let im: RegExpExecArray | null
    while ((im = invRe.exec(text)) !== null) {
      const vm = im[1].match(/verb\s*:\s*'([a-z][a-z0-9-]*)'/)
      if (!vm) continue
      const verb = vm[1]
      const endPos = im.index + im[0].length
      const hasVarArgs = /\bargs\b(?!\s*:\s*\[)/.test(im[1])
      const slice = hasVarArgs ? enclosingBodyUpTo(text, im.index, endPos) : im[1]
      const flags = [...slice.matchAll(/'(--[a-z0-9-]+)'/g)].map((x) => x[1])
      add(verb, flags)
    }

    // 3. `botApp<...>('verb', ...)` in editor/bridge.ts or callers
    const baRe = /\bbotApp(?:<[^()]*>)?\(\s*'([a-z][a-z0-9-]*)'/g
    let bm: RegExpExecArray | null
    while ((bm = baRe.exec(text)) !== null) {
      const verb = bm[1]
      const callSlice = balancedSlice(text, bm.index + bm[0].length)
      const endPos = bm.index + bm[0].length + callSlice.length
      const hasInlineArray = callSlice.includes('[')
      const slice = hasInlineArray ? callSlice : enclosingBodyUpTo(text, bm.index, endPos)
      const flags = [...slice.matchAll(/'(--[a-z0-9-]+)'/g)].map((x) => x[1])
      add(verb, flags)
    }
  }

  return calls
}

describe('wire completeness: app code <-> desktop bot.rs <-> real bot parser', () => {
  const rs = parseBotRsAllowList()
  const botParser = inspectRealBotParser()
  const frontend = extractFrontendBotCalls()

  it('finds all frontend, desktop bot.rs, and real bot verbs', () => {
    expect(Object.keys(frontend).length).toBeGreaterThanOrEqual(40)
    expect(Object.keys(rs.verbs).length).toBeGreaterThanOrEqual(40)
    expect(Object.keys(botParser).length).toBeGreaterThanOrEqual(40)
  })

  it('every verb and flag the frontend can send is allowed by desktop bot.rs', () => {
    const missingVerbs: string[] = []
    const missingFlags: string[] = []

    for (const [verb, flags] of Object.entries(frontend).sort()) {
      const rsFlags = rs.verbs[verb]
      if (!rsFlags) {
        missingVerbs.push(verb)
        continue
      }
      const allowedNames = new Set(rsFlags.map((f) => f.name))
      for (const flag of [...flags].sort()) {
        if (!allowedNames.has(flag)) {
          missingFlags.push(`${verb} ${flag}`)
        }
      }
    }

    expect({ missingVerbs, missingFlags }).toEqual({ missingVerbs: [], missingFlags: [] })
  })

  it('every verb and flag the frontend can send exists in the real bot parser', () => {
    const missingVerbs: string[] = []
    const missingFlags: string[] = []

    for (const [verb, flags] of Object.entries(frontend).sort()) {
      const botFlags = botParser[verb]
      if (!botFlags) {
        missingVerbs.push(verb)
        continue
      }
      for (const flag of [...flags].sort()) {
        if (!(flag in botFlags)) {
          missingFlags.push(`${verb} ${flag}`)
        }
      }
    }

    expect({ missingVerbs, missingFlags }).toEqual({ missingVerbs: [], missingFlags: [] })
  })

  it('compares BOTH directions between desktop bot.rs allow list and real bot parser', () => {
    const rsVerbs = new Set(Object.keys(rs.verbs))
    const pyVerbs = new Set(Object.keys(botParser))
    const feVerbs = new Set(Object.keys(frontend))

    const onlyInRs = [...rsVerbs].filter((v) => !pyVerbs.has(v)).sort()
    const onlyInBot = [...pyVerbs].filter((v) => !rsVerbs.has(v)).sort()
    const onlyInBotNotFrontend = [...pyVerbs].filter((v) => !feVerbs.has(v)).sort()
    const onlyInFrontendNotBot = [...feVerbs].filter((v) => !pyVerbs.has(v)).sort()

    const flagOnlyInRs: string[] = []
    const flagOnlyInBot: string[] = []
    const switchMismatch: string[] = []

    for (const verb of [...rsVerbs].filter((v) => pyVerbs.has(v)).sort()) {
      const rsFlags = Object.fromEntries(rs.verbs[verb].map((f) => [f.name, f]))
      const pyFlags = botParser[verb]

      for (const flag of Object.keys(rsFlags).sort()) {
        if (!(flag in pyFlags)) {
          flagOnlyInRs.push(`${verb} ${flag}`)
          continue
        }
        const rsIsSwitch = rs.switches.has(flag)
        if (rsIsSwitch !== pyFlags[flag].is_bool) {
          switchMismatch.push(
            `${verb} ${flag}: bot.rs switch=${rsIsSwitch}, bot bool=${pyFlags[flag].is_bool}`
          )
        }
      }
      for (const flag of Object.keys(pyFlags).sort()) {
        if (!(flag in rsFlags)) {
          flagOnlyInBot.push(`${verb} ${flag}`)
        }
      }
    }

    // Both directions for verbs must match with zero unknown commands.
    expect({
      onlyInRs,
      onlyInBot,
      onlyInFrontendNotBot,
      flagOnlyInRs,
      switchMismatch
    }).toEqual({
      onlyInRs: [],
      onlyInBot: [],
      onlyInFrontendNotBot: [],
      flagOnlyInRs: [],
      switchMismatch: []
    })

    // Documented bot verbs not called directly via bot_app by frontend:
    // `set-llm` is called by Rust `ai_engine_set`, not directly by `api.ts` `call()`.
    expect(onlyInBotNotFrontend).toEqual(['set-llm'])

    // Documented CLI-only flags offered by the bot parser that desktop bot.rs omits:
    // any OTHER drift in either direction fails immediately.
    expect(flagOnlyInBot).toEqual(['account-set --channel-id', 'account-set --handle'])
  })

  it('UX75: desktop bot.rs accepts account-signin-pick with --session and --channel-id (and optional --handle) without --platform, while other verbs still require youtube', () => {
    const pickMinimal = desktopCheckBotCall(
      'account-signin-pick',
      ['--session', 'sess-1234', '--channel-id', 'UCaaaaaaaaaaaaaaaaaaaaaa'],
      rs
    )
    expect(pickMinimal.ok, !pickMinimal.ok ? `bot.rs rejected valid account-signin-pick: ${pickMinimal.error}` : '').toBe(true)

    const pickWithHandle = desktopCheckBotCall(
      'account-signin-pick',
      ['--session', 'sess-1234', '--channel-id', 'UCaaaaaaaaaaaaaaaaaaaaaa', '--handle', '@studio.daily'],
      rs
    )
    expect(pickWithHandle.ok).toBe(true)

    const badChannel = desktopCheckBotCall(
      'account-signin-pick',
      ['--session', 'sess-1234', '--channel-id', 'not-a-channel-id'],
      rs
    )
    expect(badChannel.ok).toBe(false)

    const addIgChannel = desktopCheckBotCall(
      'account-add',
      ['--platform', 'instagram', '--handle', '@ig.test', '--channel-id', 'UCaaaaaaaaaaaaaaaaaaaaaa'],
      rs
    )
    expect(addIgChannel.ok).toBe(false)

    const addYtChannel = desktopCheckBotCall(
      'account-add',
      ['--platform', 'youtube', '--handle', '@yt.test', '--channel-id', 'UCaaaaaaaaaaaaaaaaaaaaaa'],
      rs
    )
    expect(addYtChannel.ok).toBe(true)
  })

  it('rejects unknown commands and unknown flags at BOTH desktop bot.rs and real bot CLI', async () => {
    const before = snapshotRealHome()
    const homes = createTempBotHomes('publikclip-wire-unknown-')
    try {
      const rsUnknown = desktopCheckBotCall('totally-unknown-command', [], rs)
      expect(rsUnknown.ok).toBe(false)
      if (!rsUnknown.ok) expect(rsUnknown.code).toBe('bad_input')

      const rsBadFlag = desktopCheckBotCall('status', ['--made-up-flag', '1'], rs)
      expect(rsBadFlag.ok).toBe(false)

      const botUnknown = await askBot(homes, 'totally-unknown-command', [])
      expect(botUnknown.json.ok).toBe(false)
      expect(botUnknown.json.code).toBe('bad_args')

      const botBadFlag = await askBot(homes, 'status', ['--made-up-flag'])
      expect(botBadFlag.json.ok).toBe(false)
      expect(botBadFlag.json.code).toBe('bad_args')
    } finally {
      homes.cleanup()
      assertRealHomeUntouched(before)
    }
  })
})
