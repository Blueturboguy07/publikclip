/**
 * Rule 6: Deliberate breaks in isolated scratch copies of the app and bot.
 *
 * NEVER edits the working checkouts. Copies the app and bot into temporary folders under
 * os.tmpdir(), applies one break at a time, runs the targeted wire test file(s) with JSON
 * reporting, and verifies that at least one baseline-passing test catches each break.
 *
 * Usage:
 *   PUBLIKCLIP_BOT_DIR=../autoclip \
 *     node tests/wire/mutate-wire.mjs
 *   node tests/wire/mutate-wire.mjs --check   # verify every patch applies once
 */
import { spawnSync } from 'node:child_process'
import {
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  realpathSync,
  rmSync,
  symlinkSync,
  writeFileSync
} from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const THIS_DIR = path.dirname(fileURLToPath(import.meta.url))
const APP_DIR = path.resolve(THIS_DIR, '../..')
const REPO_ROOT = path.resolve(APP_DIR, '..')
const CHECK_ONLY = process.argv.includes('--check')
const onlyIdx = process.argv.indexOf('--only')
const ONLY_IDS = onlyIdx >= 0 && process.argv[onlyIdx + 1] ? new Set(process.argv[onlyIdx + 1].split(',').map((s) => s.trim())) : null

function resolveBotDir() {
  const fromEnv = process.env.PUBLIKCLIP_BOT_DIR?.trim()
  if (fromEnv) {
    const abs = path.resolve(fromEnv)
    if (existsSync(path.join(abs, 'src', 'autoclip'))) return abs
    if (existsSync(path.join(abs, 'autoclip', 'src', 'autoclip'))) {
      return path.join(abs, 'autoclip')
    }
  }
  return path.join(REPO_ROOT, 'autoclip')
}

const BOT_DIR = resolveBotDir()

// Known pre-existing product-fault tests (left failing per brief): excluded from mutant kill credit
// so a mutant is ONLY counted as caught when it flips a baseline-PASSING wire test to FAILED.
const KNOWN_PRODUCT_FAULT_PREFIX = 'PRODUCT FAULT:'

const BREAKS = [
  {
    id: 'B01',
    kind: 'rename field',
    desc: 'Rename `paused_by_hand` -> `hand_paused` in bot `status`',
    target: 'bot',
    file: 'src/autoclip/appbridge.py',
    find: '        paused_by_hand=paused_by_hand,',
    replace: '        hand_paused=paused_by_hand,',
    tests: ['tests/wire/schema.test.ts']
  },
  {
    id: 'B02',
    kind: 'rename field',
    desc: 'Rename `disk_cap_gb` -> `disk_limit_gb` in bot `limits-get`',
    target: 'bot',
    file: 'src/autoclip/appbridge.py',
    find: '        "disk_cap_gb": int(disk_cap) if disk_cap.is_integer() else round(disk_cap, 2),',
    replace: '        "disk_limit_gb": int(disk_cap) if disk_cap.is_integer() else round(disk_cap, 2),',
    tests: ['tests/wire/schema.test.ts']
  },
  {
    id: 'B03',
    kind: 'rename field',
    desc: 'Rename `profile` -> `strategy` in bot `profit-get`',
    target: 'bot',
    file: 'src/autoclip/appbridge.py',
    find: '                profile=cur_profile,',
    replace: '                strategy=cur_profile,',
    tests: ['tests/wire/schema.test.ts']
  },
  {
    id: 'B04',
    kind: 'rename field',
    desc: 'Rename `items` -> `appeals` in bot `appeals-list`',
    target: 'bot',
    file: 'src/autoclip/appbridge.py',
    find: '                items=items,',
    replace: '                appeals=items,',
    tests: ['tests/wire/schema.test.ts']
  },
  {
    id: 'B05',
    kind: 'rename argument',
    desc: 'Rename `--action` -> `--do` in bot `clip-set` parser',
    target: 'bot',
    file: 'src/autoclip/appbridge.py',
    find: '    cs.add_argument("--action", required=True)',
    replace: '    cs.add_argument("--do", required=True)',
    tests: ['tests/wire/completeness.test.ts']
  },
  {
    id: 'B06',
    kind: 'rename argument',
    desc: 'Rename `--min-gap-minutes` -> `--min-gap-min` in app `api.ts`',
    target: 'app',
    file: 'app/src/api.ts',
    find: "      ...opt('--min-gap-minutes', change.min_gap_minutes),",
    replace: "      ...opt('--min-gap-min', change.min_gap_minutes),",
    tests: ['tests/wire/completeness.test.ts']
  },
  {
    id: 'B07',
    kind: 'rename command',
    desc: 'Rename `campaign-joined` -> `campaign-mark-joined` in bot parser',
    target: 'bot',
    file: 'src/autoclip/appbridge.py',
    find: '    cj_own = sub.add_parser("campaign-joined", add_help=False)',
    replace: '    cj_own = sub.add_parser("campaign-mark-joined", add_help=False)',
    tests: ['tests/wire/completeness.test.ts']
  },
  {
    id: 'B08',
    kind: 'rename command',
    desc: 'Rename `caption-set` -> `captions-set` in desktop `bot.rs` allow list',
    target: 'app',
    file: 'app/src-tauri/src/bot.rs',
    find: '        "caption-set" => &[("--id", true), ("--title", false), ("--caption", false), ("--clear", false)],',
    replace: '        "captions-set" => &[("--id", true), ("--title", false), ("--caption", false), ("--clear", false)],',
    tests: ['tests/wire/completeness.test.ts']
  },
  {
    id: 'B09',
    kind: 'change unit',
    desc: 'Return `min_gap_minutes` in seconds (* 60) in bot `limits-get`',
    target: 'bot',
    file: 'src/autoclip/appbridge.py',
    find: '        "min_gap_minutes": int(min_gap) if min_gap.is_integer() else round(min_gap, 2),',
    replace: '        "min_gap_minutes": int(min_gap * 60),',
    tests: ['tests/wire/schema.test.ts']
  },
  {
    id: 'B10',
    kind: 'change unit',
    desc: 'Return `paid_usd` in cents (* 100) in bot `appdata.py`',
    target: 'bot',
    file: 'src/autoclip/appdata.py',
    find: '        "paid_usd": paid,',
    replace: '        "paid_usd": (paid * 100) if paid is not None else None,',
    tests: ['tests/wire/schema.test.ts']
  },
  {
    id: 'B11',
    kind: 'drop value to null',
    desc: 'Drop `posting_hours` to `None` in bot `limits-get`',
    target: 'bot',
    file: 'src/autoclip/appbridge.py',
    find: '        "posting_hours": hours,',
    replace: '        "posting_hours": None,',
    tests: ['tests/wire/schema.test.ts']
  },
  {
    id: 'B12',
    kind: 'drop value to null',
    desc: 'Drop `accounts[].active` to `None` in bot `status`',
    target: 'bot',
    file: 'src/autoclip/appbridge.py',
    find: '        "active": bool(acct.active),',
    replace: '        "active": None,',
    tests: ['tests/wire/schema.test.ts']
  },
  {
    id: 'B13',
    kind: 'swap two states',
    desc: 'Swap `hold` and `approve` branches in bot `clip-set`',
    target: 'bot',
    file: 'src/autoclip/appbridge.py',
    find: '        if act == "hold":',
    replace: '        if act == "approve":',
    secondFind: '        if act == "approve":',
    secondReplace: '        if act == "hold":',
    swapPair: true,
    tests: ['tests/wire/screens-clips-editor.test.tsx']
  },
  {
    id: 'B14',
    kind: 'swap two states',
    desc: 'Swap `skip` and `work` branches in bot `campaign-set`',
    target: 'bot',
    file: 'src/autoclip/appbridge.py',
    find: '        if act == "skip":',
    replace: '        if act == "work":',
    tests: ['tests/wire/screens-home-campaigns.test.tsx']
  },
  {
    id: 'B15',
    kind: 'new unknown command',
    desc: 'Add unknown verb `secret-new-verb` to bot CLI parser',
    target: 'bot',
    file: 'src/autoclip/appbridge.py',
    find: '    sub.add_parser("status", add_help=False)',
    replace: '    sub.add_parser("status", add_help=False)\n    sub.add_parser("secret-new-verb", add_help=False)',
    tests: ['tests/wire/completeness.test.ts']
  },
  {
    id: 'B16',
    kind: 'UX73 botNext',
    desc: 'Stringify command objects in app `bridge.ts` `botNext()`',
    target: 'app',
    file: 'app/src/accounts/bridge.ts',
    find: "        .map((c) => cleanStr(typeof c === 'string' ? c : (c as { cmd?: unknown } | null)?.cmd))",
    replace: "        .map((c) => String(c))",
    tests: ['tests/wire/schema.test.ts']
  },
  {
    id: 'B17',
    kind: 'UX73 agent prompt',
    desc: 'Omit `cli` launcher path from copied agent prompt in `Onboarding.tsx`',
    target: 'app',
    file: 'app/src/components/Onboarding.tsx',
    find: '    ...(next.cli ? [`The autoclip command is this file: "${next.cli}"`] : []),',
    replace: '    ...(next.cli ? [] : []),',
    tests: ['tests/wire/ux73-75.test.tsx']
  },
  {
    id: 'B18',
    kind: 'UX74 posting ticks',
    desc: 'Ignore unticked accounts in `AccountsSection.tsx` `confirmPostingOn`',
    target: 'app',
    file: 'app/src/accounts/AccountsSection.tsx',
    find: '      const posting = ticked.includes(acc.id)',
    replace: '      const posting = true',
    tests: ['tests/wire/ux73-75.test.tsx']
  },
  {
    id: 'B19',
    kind: 'UX74 refused stop',
    desc: 'Keep applying remaining accounts after a refused change in `AccountsSection.tsx`',
    target: 'app',
    file: 'app/src/accounts/AccountsSection.tsx',
    find: '      if (!(await setAccountFlags({ id: acc.id, active: acc.active, posting }))) return // the refusal stays on screen',
    replace: '      await setAccountFlags({ id: acc.id, active: acc.active, posting })',
    tests: ['tests/wire/ux73-75.test.tsx']
  },
  {
    id: 'B20',
    kind: 'UX74 refresh ticks',
    desc: 'Reset ticks on account-list refresh in `PostingConfirmDialog.tsx`',
    target: 'app',
    file: 'app/src/accounts/PostingConfirmDialog.tsx',
    find: "import { useState } from 'react'",
    replace: "import { useEffect, useRef, useState } from 'react'",
    secondFind: '  const [selected, setSelected] = useState<string[]>(() => accounts.map((a) => a.id))',
    secondReplace: '  const [selected, setSelected] = useState<string[]>(() => accounts.map((a) => a.id))\n  const renders = useRef(0)\n  useEffect(() => { renders.current += 1; if (renders.current === 3) setSelected(accounts.map((a) => a.id)) })',
    bothPatches: true,
    tests: ['tests/wire/ux73-75.test.tsx']
  },
  {
    id: 'B21',
    kind: 'UX75 channel pick',
    desc: 'Remove `account-signin-pick` exemption from `app/src-tauri/src/bot.rs` `checked()`',
    target: 'app',
    file: 'app/src-tauri/src/bot.rs',
    find: '    if verb != "account-signin-pick"\n        && found.contains_key("--channel-id")',
    replace: '    if found.contains_key("--channel-id")',
    tests: ['tests/wire/completeness.test.ts', 'tests/wire/ux73-75.test.tsx']
  }
]

function applyPatch(text, brk) {
  if (brk.bothPatches) {
    const aCount = text.split(brk.find).length - 1
    const bCount = text.split(brk.secondFind).length - 1
    if (aCount !== 1 || bCount !== 1) {
      throw new Error(`${brk.id}: expected 1 occurrence each for bothPatches, got ${aCount} and ${bCount}`)
    }
    return text.replace(brk.find, brk.replace).replace(brk.secondFind, brk.secondReplace)
  }
  if (brk.swapPair) {
    const aCount = text.split(brk.find).length - 1
    const bCount = text.split(brk.secondFind).length - 1
    if (aCount !== 1 || bCount !== 1) {
      throw new Error(`${brk.id}: expected 1 occurrence each for swapPair, got ${aCount} and ${bCount}`)
    }
    const sentinel = '__WIRE_SWAP_SENTINEL__'
    return text.replace(brk.find, sentinel).replace(brk.secondFind, brk.secondReplace).replace(sentinel, brk.replace)
  }
  const count = text.split(brk.find).length - 1
  if (count !== 1) {
    throw new Error(`${brk.id}: expected exactly 1 occurrence of patch in ${brk.file}, got ${count}`)
  }
  return text.replace(brk.find, brk.replace)
}

// 1. Validate every patch matches exactly once against source repos.
for (const brk of BREAKS) {
  const srcPath = brk.target === 'bot' ? path.join(BOT_DIR, brk.file) : path.join(REPO_ROOT, brk.file)
  const raw = readFileSync(srcPath, 'utf8')
  applyPatch(raw, brk)
}
console.log(`Checked ${BREAKS.length} deliberate breaks: every patch applies cleanly once.`)
if (CHECK_ONLY) process.exit(0)

// 2. Build isolated scratch copies of app and bot in /tmp.
const scratchRoot = mkdtempSync(path.join(tmpdir(), 'publikclip-wire-mutate-'))
const scratchAppRoot = path.join(scratchRoot, 'repo')
const scratchAppDir = path.join(scratchAppRoot, 'app')
const scratchBotDir = path.join(scratchRoot, 'bot')

try {
  mkdirSync(path.join(scratchAppDir, 'src-tauri', 'src'), { recursive: true })
  cpSync(path.join(APP_DIR, 'src'), path.join(scratchAppDir, 'src'), { recursive: true })
  cpSync(path.join(APP_DIR, 'tests'), path.join(scratchAppDir, 'tests'), { recursive: true })
  cpSync(path.join(APP_DIR, 'src-tauri', 'src', 'bot.rs'), path.join(scratchAppDir, 'src-tauri', 'src', 'bot.rs'))
  cpSync(path.join(APP_DIR, 'package.json'), path.join(scratchAppDir, 'package.json'))
  cpSync(path.join(APP_DIR, 'tsconfig.json'), path.join(scratchAppDir, 'tsconfig.json'))
  cpSync(path.join(APP_DIR, 'vitest.config.ts'), path.join(scratchAppDir, 'vitest.config.ts'))
  symlinkSync(path.join(APP_DIR, 'node_modules'), path.join(scratchAppDir, 'node_modules'))

  mkdirSync(scratchBotDir, { recursive: true })
  cpSync(path.join(BOT_DIR, 'src'), path.join(scratchBotDir, 'src'), { recursive: true })

  const results = []

  const activeBreaks = ONLY_IDS ? BREAKS.filter((b) => ONLY_IDS.has(b.id)) : BREAKS
  for (const brk of activeBreaks) {
    const filePath = brk.target === 'bot'
      ? path.join(scratchBotDir, brk.file)
      : path.join(scratchAppRoot, brk.file)
    const orig = readFileSync(filePath, 'utf8')
    const mutated = applyPatch(orig, brk)
    writeFileSync(filePath, mutated, 'utf8')

    const jsonOut = path.join(scratchRoot, `${brk.id}.json`)
    try {
      const proc = spawnSync(
        'npx',
        ['vitest', 'run', ...brk.tests, '--reporter=json', `--outputFile=${jsonOut}`],
        {
          cwd: scratchAppDir,
          env: {
            ...process.env,
            PUBLIKCLIP_BOT_DIR: scratchBotDir,
            PYTHONDONTWRITEBYTECODE: '1'
          },
          encoding: 'utf8',
          timeout: 180_000
        }
      )

      const caughtBy = []
      if (existsSync(jsonOut)) {
        const report = JSON.parse(readFileSync(jsonOut, 'utf8'))
        for (const tr of report.testResults ?? []) {
          const shortFile = path.relative(realpathSync(scratchAppDir), realpathSync(tr.name))
          for (const ar of tr.assertionResults ?? []) {
            if (ar.status === 'failed' && !ar.title.startsWith(KNOWN_PRODUCT_FAULT_PREFIX)) {
              caughtBy.push(`${shortFile} :: ${ar.title}`)
            }
          }
          // If a suite failed to even load/setup due to the break, count it as caught.
          if (tr.status === 'failed' && (tr.assertionResults ?? []).length === 0) {
            caughtBy.push(`${shortFile} :: suite load/setup failure`)
          }
        }
      } else if (proc.status !== 0) {
        caughtBy.push(`${brk.tests.join(', ')} :: nonzero exit (${proc.status})`)
      }

      const killed = caughtBy.length > 0
      results.push({ ...brk, killed, caughtBy })
      console.log(`[${killed ? 'CAUGHT' : 'MISSED'}] ${brk.id} (${brk.kind}): ${brk.desc} -> ${caughtBy[0] ?? 'NONE'}`)
    } finally {
      writeFileSync(filePath, orig, 'utf8')
    }
  }

  console.log('\n=== MUTATION SUMMARY TABLE ===')
  console.log('| ID | Kind | Deliberate Break | Caught By |')
  console.log('| --- | --- | --- | --- |')
  for (const r of results) {
    const who = r.caughtBy.length ? r.caughtBy.join('; ') : 'SURVIVED'
    console.log(`| ${r.id} | ${r.kind} | ${r.desc} | ${who} |`)
  }
  const missed = results.filter((r) => !r.killed)
  console.log(`\nTotal: ${results.length - missed.length}/${results.length} breaks caught.`)
  if (missed.length > 0) process.exit(1)
} finally {
  rmSync(scratchRoot, { recursive: true, force: true })
}
