import { execFileSync } from 'node:child_process'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  botEnv,
  createTempBotHomes,
  resolveBotDir,
  resolveBotPython,
  type TempBotHomes
} from './desktop-bridge'

const THIS_DIR = path.dirname(fileURLToPath(import.meta.url))
const SEED_SCRIPT = path.join(THIS_DIR, 'seed_business.py')

export interface SeededBusiness {
  homes: TempBotHomes
  accounts: {
    yt_main: string
    ig_main: string
    tt_signin: string
    ig_blocked: string
    yt_paused: string
  }
  campaigns: {
    joined: string
    joined_key: string
    open_clipster: string
    open_clipster_key: string
    open_vyro: string
    open_vyro_key: string
    paused: string
    paused_key: string
    closed: string
    closed_key: string
  }
  clips: {
    ready_editable: string
    ready_second: string
    held: string
    failed: string
    posted_paid: string
    posted_unknown: string
    unpaid_posted: string
    unpaid_ready: string
    rejected_1: string
    rejected_2: string
  }
  appeals: {
    waiting_1: string
    waiting_2: string
    evidence_png: string
  }
  files: {
    local_clip_a: string
    local_clip_b: string
    missing_clip: string
    spent_cleanable: string
  }
}

export function seedSmallBusiness(botDir = resolveBotDir()): SeededBusiness {
  const homes = createTempBotHomes('publikclip-wire-biz-')
  try {
    const out = execFileSync(resolveBotPython(), [SEED_SCRIPT], {
      env: botEnv(homes, botDir),
      encoding: 'utf8',
      timeout: 30_000
    })
    const meta = JSON.parse(out.trim().split(/\r?\n/).pop()!)
    return { homes, ...meta }
  } catch (err) {
    homes.cleanup()
    throw err
  }
}
