// OS11: on Home, Clips, Campaigns and Research, from 900 to 1600 px, with the pictures loaded, no words and no
// picture lie over other words or another picture. jsdom does no layout, so this needs a real browser.
// Run after `npx vite build`:  PLAYWRIGHT=/path/to/node_modules/playwright node tests/layout.mjs
// Made-up data only. No server: the built files are handed to the browser by request interception.
import { readFileSync, existsSync } from 'node:fs'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import { crc32, deflateSync } from 'node:zlib'

const require = createRequire(import.meta.url)
const { chromium, webkit } = require(process.env.PLAYWRIGHT ?? 'playwright')
const dist = fileURLToPath(new URL('../dist/', import.meta.url))
const engine = process.env.ENGINE === 'webkit' ? webkit : chromium

const at = (min) => new Date(Date.now() - min * 60_000).toISOString()
const long = 'A very long made up title that goes on and on about everything that happened last night'
const longC = 'The Exceedingly Long Made Up Campaign Name Of The Second Season Special'
const word = 'Unbrokenwordwithoutanyspaceatallthatkeepsgoingforever'
// only https pictures are shown (OS6)
const PIC = 'https://app.test/pic.png'
const accounts = ['zz_alpha_with_a_rather_long_handle', 'zz_beta', 'zz_gamma']
const states = ['submitted', 'approved', 'paid', 'rejected', undefined]
const posts = Array.from({ length: 24 }, (_, i) => ({
  id: i + 1, account: accounts[i % 3], platform: ['youtube', 'instagram', 'tiktok'][i % 3],
  title: i % 7 === 3 ? word : i % 2 ? long : `Clip ${i}`, campaign: i % 2 ? longC : 'Made Up Show', campaign_key: i % 2 ? 'k2' : 'k1',
  url: `https://youtu.be/madeupvid${String(i).padStart(2, '0')}`, posted_at: at(100 + i * 700), submission: states[i % 5],
  views: i % 6 === 5 ? null : 1234567 * (i % 4), views_at: at(30), need: 4_500_000, est_usd: i % 4 === 0 ? 0.001 : 12345.67,
  net_usd: i % 5 === 2 ? 23456.78 : undefined, thumb_url: i % 4 === 1 ? undefined : PIC,
  rejection_note: 'Made-up reason that is long enough to need a second line on any narrow screen', unpaid: i % 11 === 10
}))
const status = {
  time: at(2), loop: { alive: true }, paused: false, muted: [], needs_you: [{ account: accounts[0], code: 'login_required', since: at(500) }],
  blocks: [], errors: ['no space left on device', 'zq fault', 'unreadable data: metrics: 3 rows'],
  earnings: { paid_usd: 1234567.89, est_usd: 1, views: 987654321, posts: 24, tracked: 20, last_tracked: at(60) },
  money: { approved_net_usd: 1234567.25, pending_net_usd: 7654321.5 },
  posts, recent_posts: posts, posts_today: { [accounts[0]]: 3 },
  post_plan: accounts.map((account, i) => ({ account, platform: 'youtube', next_slot_at: at(-90 * (i + 1)), clip_title: long, campaign: longC })),
  stored_clips: [{ clip_id: 'k9', title: long, account: 'zz_beta', platform: 'youtube', state: 'held', why: 'Made-up hold reason that is long', made_at: at(10), thumb_url: PIC }],
  campaigns: [
    { id: 'c1', key: 'k1', title: 'Made Up Show', source: 'vyro', status: 'joined', cpm: { youtube: 0.405, tiktok: 0.41, instagram: 12.5 }, need: { youtube: 4_500_000, tiktok: 500, instagram: null }, budget_total: 1_000_000, budget_spent: 140, ready: 3, posted: 5 },
    { id: 'c2', key: 'k2', title: longC, source: 'clipster', status: 'open', cpm: { youtube: 2 }, need: { youtube: 500 }, budget_total: 100, budget_spent: 140 },
    { id: 'c3', title: word, source: 'vyro', status: 'paused', cpm: { youtube: 7 } }
  ],
  expected: accounts.map((account) => ({ account, platform: 'youtube', median_views: 1000, campaigns: [{ campaign: 'c1', need: 4_500_000, expected_usd: 12345.67, reason: 'Made-up why.' }] })),
  research: {
    learned: ['bold', 'plain', word].map((arm, i) => ({ dimension: 'caption_preset', arm, n: 8 + i, views_mean: 4_000_000 - i * 1_000_000 })),
    references: [1, 2, 3].map((i) => ({ url: `https://youtu.be/refrefref0${i}`, title: i === 1 ? word : long, status: 'new', thumbnail: PIC, channel: 'Someone With A Long Channel Name', metrics: { perf: 30 * i, views: 5_000_000 } })),
    changes: [{ ts: at(5), line: long, n_obs: 17 }]
  }
}
// a grey picture of 480 by 360: a blank one of 120 by 90 or smaller counts as not loaded (OS6)
const chunk = (type, data) => {
  const body = Buffer.concat([Buffer.from(type), data])
  const out = Buffer.alloc(body.length + 8)
  out.writeUInt32BE(data.length, 0); body.copy(out, 4); out.writeUInt32BE(crc32(body), body.length + 4)
  return out
}
const header = Buffer.alloc(13)
header.writeUInt32BE(480, 0); header.writeUInt32BE(360, 4); header[8] = 8
const png = Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), chunk('IHDR', header), chunk('IDAT', deflateSync(Buffer.alloc(481 * 360, 128).map((v, i) => (i % 481 ? v : 0)))), chunk('IEND', Buffer.alloc(0))])

const fake = (status) => {
  localStorage.clear()
  const answers = {
    desk_read: { ok: true, source: 'published', status },
    get_setup_state: { has_gemini_key: true, onboarded: true },
    research_status: { available: true, home: '/tmp/made-up' },
    research_tool: { ok: true, last_run: null, cooldowns: [], suggestions: [], connections: [] },
    marketplace_campaigns: { ok: true, counts: { total: 0, contentrewards: 0, clipster: 0, vyro: 0, beast_games: 0 }, campaigns: [] },
    marketplace_earnings: { ok: true, total: 0, approved: 0, paid: 0, pending: 0, rejected: 0, accrued_gross_usd: 0, accrued_net_usd: 0, paid_usd: 0, by_marketplace: {}, submissions: [] },
    ig_status: { connected: false }, ig_tool: null, list_job_dirs: [], publik_status: null, publik_refresh: null,
    check_update: { current: '0', latest: null, update_available: false, url: '' }
  }
  window.isTauri = true
  window.__TAURI_INTERNALS__ = {
    metadata: { currentWindow: { label: 'main' }, currentWebview: { label: 'main', windowLabel: 'main' } },
    invoke: async (cmd) => (cmd in answers ? answers[cmd] : null),
    transformCallback: () => 1, unregisterCallback: () => {}, convertFileSrc: (p) => p
  }
  window.__TAURI_EVENT_PLUGIN_INTERNALS__ = { unregisterListener: () => {} }
}

const overlaps = () => {
  const boxes = []
  const clip = (el, r) => {
    let { left, top, right, bottom } = r
    for (let a = el; a && a !== document.documentElement; a = a.parentElement) {
      const s = getComputedStyle(a)
      if (s.overflowX !== 'visible' || s.overflowY !== 'visible') {
        const c = a.getBoundingClientRect()
        left = Math.max(left, c.left); right = Math.min(right, c.right); top = Math.max(top, c.top); bottom = Math.min(bottom, c.bottom)
      }
    }
    return { left, top, right, bottom }
  }
  const root = document.querySelector('dialog[open]') ?? document.body
  const shown = (el) => el.checkVisibility({ opacityProperty: true, visibilityProperty: true, contentVisibilityAuto: true })
  const add = (el, rect, what) => {
    const r = clip(el, rect)
    if (r.right - r.left > 2 && r.bottom - r.top > 2) boxes.push({ ...r, what, el })
  }
  const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT)
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    const el = n.parentElement
    if (!n.textContent.trim() || !shown(el) || el.closest('title, option')) continue
    const range = document.createRange()
    range.selectNodeContents(n)
    // half the leading is not a word: the line box is shrunk to the letters
    for (const r of range.getClientRects()) add(el, { left: r.left, right: r.right, top: r.top + r.height * 0.15, bottom: r.bottom - r.height * 0.15 }, n.textContent.trim().slice(0, 50))
  }
  for (const img of root.querySelectorAll('img')) if (shown(img)) add(img, img.getBoundingClientRect(), 'picture')
  const out = []
  for (let i = 0; i < boxes.length; i++)
    for (let j = i + 1; j < boxes.length; j++) {
      const a = boxes[i], b = boxes[j]
      if (a.el === b.el) continue
      const w = Math.min(a.right, b.right) - Math.max(a.left, b.left)
      const h = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top)
      if (w > 1.5 && h > 1.5) out.push(`"${a.what}" over "${b.what}" by ${Math.round(w)}x${Math.round(h)}`)
    }
  return { out, boxes: boxes.length, pictures: boxes.filter((b) => b.what === 'picture').length }
}

const browser = await engine.launch(process.env.BROWSER_PATH ? { executablePath: process.env.BROWSER_PATH } : {})
const page = await browser.newPage({ viewport: { width: 1200, height: 900 } })
const errors = []
page.on('pageerror', (e) => errors.push(String(e)))
await page.route('**/*', (route) => {
  const url = new URL(route.request().url())
  if (route.request().resourceType() === 'image') return route.fulfill({ body: png, contentType: 'image/png' })
  if (url.host !== 'app.test') return route.abort()
  if (url.pathname === '/pic.png') return route.fulfill({ body: png, contentType: 'image/png' })
  const file = dist + (url.pathname === '/' ? 'index.html' : url.pathname.slice(1))
  if (!existsSync(file)) return route.fulfill({ status: 404, body: '' })
  const type = file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : file.endsWith('.html') ? 'text/html' : 'application/octet-stream'
  return route.fulfill({ body: readFileSync(file), contentType: type })
})
await page.addInitScript(fake, status)
await page.goto('http://app.test/')

let bad = 0
for (const name of ['Home', 'Clips', 'Campaigns', 'Research']) {
  await page.getByRole('button', { name: new RegExp(`^${name}`) }).first().click()
  await page.waitForTimeout(600)
  for (let width = 900; width <= 1600; width += 50) {
    await page.setViewportSize({ width, height: 900 })
    await page.waitForTimeout(150)
    const r = await page.evaluate(overlaps)
    const wide = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
    console.log(`OS11 ${name} ${width}: ${r.boxes} boxes, ${r.pictures} pictures, ${r.out.length} overlaps${wide > 0 ? `, page ${wide}px wider than the window` : ''}`)
    for (const line of r.out.slice(0, 5)) console.log(`   ${line}`)
    bad += r.out.length
    if (r.out.length && process.env.SHOTS && (width === 900 || width === 1000 || width === 1500)) await page.screenshot({ path: `${process.env.SHOTS}/${name}-${width}.png`, fullPage: true })
  }
}
if (errors.length) console.log('page errors:', errors.slice(0, 3).join(' | '))
await browser.close()
console.log(`OS11 total overlaps: ${bad}`)
process.exit(bad || errors.length ? 1 : 0)
