// One small world for the real app: its own home, its own publik (local), its own `uv`.
// The app is the debug build with another bundle id (README.md), so it never meets an
// installed publikclip. Nothing here reads or writes the person's own ~/.publikclip.
import { spawn, execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { fileURLToPath, pathToFileURL } from 'node:url'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { config } from './vite.config.mjs'

const here = fileURLToPath(new URL('.', import.meta.url))
const appDir = path.resolve(here, '../../app')
export const PORT = 14391
export const BINARY = process.env.STOPTEST_APP ?? path.join(appDir, 'src-tauri/target/debug/publikclip-app')
const vite = await import(pathToFileURL(createRequire(appDir + '/package.json').resolve('vite')).href)

export const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
/** Waits for a fact, never for a fixed time. */
export async function until(what, fact, ms = 20_000) {
  const end = Date.now() + ms
  let last
  for (;;) {
    last = await fact()
    if (last) return last
    if (Date.now() > end) throw new Error(`waited ${ms} ms and it did not happen: ${what}`)
    await sleep(40)
  }
}

/** mulberry32: the same seed gives the same people, trees and moments every time. */
export function dice(seed) {
  let a = seed >>> 0
  const next = () => {
    a = (a + 0x6d2b79f5) | 0
    let t = Math.imul(a ^ (a >>> 15), 1 | a)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
  return {
    next,
    int: (lo, hi) => lo + Math.floor(next() * (hi - lo + 1)),
    chance: (p) => next() < p,
    pick: (list) => list[Math.floor(next() * list.length)]
  }
}

export class World {
  static async start(opts = {}) {
    const w = new World()
    w.dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'stopdel-')))
    w.home = path.join(w.dir, 'home/.publikclip')
    w.jobs = path.join(w.home, 'jobs')
    for (const d of [w.jobs, w.dir + '/bin', w.dir + '/home/Downloads', w.dir + '/home/Movies']) fs.mkdirSync(d, { recursive: true })
    if (!opts.firstStart) fs.writeFileSync(path.join(w.home, 'onboarded'), '1')
    fs.copyFileSync(opts.uv ?? here + 'fake_uv.py', w.dir + '/bin/uv')
    fs.chmodSync(w.dir + '/bin/uv', 0o755)
    w.scenario({})
    w.waiting = {}
    w.queue = { main: [], gate: [] }
    w.answers = new Map()
    w.seen = { main: 0, gate: 0 }
    w.n = 0
    w.vite = await vite.createServer(config(PORT, (req, res, next) => w.route(req, res, next)))
    await w.vite.listen()
    w.publik = spawn('python3', [here + '../live-proof/fake-publik.py', String(PORT + 1), 'claimed'], { stdio: 'ignore' })
    w.env = {
      PATH: `${w.dir}/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin`,
      HOME: w.dir + '/home', USER: os.userInfo().username, TMPDIR: os.tmpdir(), LANG: 'en_US.UTF-8',
      PUBLIKCLIP_HOME: w.home, PUBLIK_ORIGIN: `http://127.0.0.1:${PORT + 1}`, PUBLIK_API_KEY: 'pk_ci_fake',
      PUBLIK_API_BASE_URL: `http://127.0.0.1:${PORT + 1}/api/v1`, DO_NOT_TRACK: '1', PUBLIK_NO_AUTO_UPDATE: '1', CI: '1',
      ...opts.env
    }
    w.log = fs.openSync(w.dir + '/app.log', 'a')
    await w.open()
    return w
  }

  async open() {
    // These tests ask the app to delete '/', '..' and more. If it ever obeys, the system says no:
    // nothing outside this world and the app's own caches can be deleted or moved.
    const own = `(subpath ${JSON.stringify(this.dir)}) (regex #"/Library/(WebKit|Caches|HTTPStorages|Saved Application State)/(com\\.publikhq\\.publikclip\\.stoptest|publikclip-app)")`
    const fence = `(version 1)(allow default)(deny file-write-unlink)(allow file-write-unlink ${own})`
    this.app = spawn('/usr/bin/sandbox-exec', ['-p', fence, BINARY, '-ApplePersistenceIgnoreState', 'YES'], { env: this.env, stdio: ['ignore', this.log, this.log] })
    this.exited = null
    this.gone = new Promise((r) => this.app.on('exit', (code, sig) => { this.exited = { code, sig }; r(this.exited) }))
    const before = this.seen.main
    await until('the main window opens', () => this.seen.main > before || this.exited, 60_000)
    if (this.exited) throw new Error('the app ended at start: ' + fs.readFileSync(this.dir + '/app.log', 'utf8').slice(-800))
    await until('the page shows', () => this.page(() => !!document.querySelector('.studio, .onboarding, main, button')), 30_000)
  }

  /* ---------- the page ---------- */
  route(req, res, next) {
    const url = new URL(req.url, 'http://x')
    if (url.pathname !== '/__driver') return next()
    const page = url.searchParams.get('page')
    let body = ''
    req.on('data', (d) => (body += d))
    req.on('end', () => {
      if (!body) this.seen[page]++
      else {
        const { id, value, error } = JSON.parse(body)
        const a = this.answers.get(id)
        this.answers.delete(id)
        error === undefined ? a?.yes(value) : a?.no(new Error('in the page: ' + error))
      }
      const give = () => {
        clearTimeout(timer)
        this.waiting[page] = null
        res.setHeader('content-type', 'application/json')
        res.end(this.queue[page].shift())
      }
      const timer = setTimeout(() => { this.waiting[page] = null; res.statusCode = 204; res.end() }, 5000)
      if (this.queue[page].length) give()
      else this.waiting[page] = give
    })
  }

  /** Runs a function in the app's page and gives its value. */
  page(fn, ...args) {
    if (this.exited) return Promise.reject(new Error('the app is gone'))
    const id = ++this.n
    const code = `(${fn})(...${JSON.stringify(args)})`
    return new Promise((yes, no) => {
      const timer = setTimeout(() => { this.answers.delete(id); no(new Error('the page did not answer in 60 s: ' + code.slice(0, 200))) }, 60_000)
      this.answers.set(id, { yes: (v) => { clearTimeout(timer); yes(v) }, no: (e) => { clearTimeout(timer); no(e) } })
      this.gone.then(() => { clearTimeout(timer); no(new Error('the app is gone')) })
      this.queue.main.push(JSON.stringify({ id, code }))
      this.waiting.main?.()
    })
  }

  /** The app's own command, as the page calls it: { ok, error, t0, t1 }. */
  call(cmd, args = {}) {
    return this.page(async (cmd, args) => {
      const t0 = Date.now()
      try { const value = await window.__realInvoke(cmd, args); return { ok: true, value, t0, t1: Date.now() } }
      catch (e) { return { ok: false, error: String(e), t0, t1: Date.now() } }
    }, cmd, args)
  }

  text() { return this.page(() => window.__text()) }
  /** Clicks the one visible button with this label (or label pattern source). */
  async click(label, within) {
    const re = label instanceof RegExp
    return this.page((src, re, within) => {
      const root = within ? document.querySelector(within) : document
      const found = window.__button(re ? new RegExp(src, 'i') : src, root)
      if (found.length !== 1) throw new Error(`${found.length} buttons "${src}" in: ${window.__text().slice(0, 600)}`)
      if (found[0].disabled) throw new Error(`button "${src}" is disabled`)
      found[0].click()
      return found[0].innerText
    }, re ? label.source : label, re, within)
  }
  has(label) {
    const re = label instanceof RegExp
    return this.page((src, re) => window.__button(re ? new RegExp(src, 'i') : src).length, re ? label.source : label, re)
  }
  /** Types a path or link in the source box, as a person who pastes it. */
  source(value) {
    return this.page((value) => {
      const box = document.querySelector('.input-row input')
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(box, value)
      box.dispatchEvent(new Event('input', { bubbles: true }))
    }, value)
  }
  events() { return this.page(() => window.__events) }
  calls(cmd) { return this.page((cmd) => window.__calls.filter((c) => !cmd || c.cmd === cmd), cmd ?? null) }
  forget() { return this.page(() => { window.__events.length = 0; window.__calls.length = 0 }) }

  /* ---------- the pipelines ---------- */
  scenario(plan) { fs.writeFileSync(this.dir + '/scenario.json', JSON.stringify(plan)) }
  lines(name) {
    try { return fs.readFileSync(path.join(this.dir, name), 'utf8').split('\n').filter(Boolean).map((l) => JSON.parse(l)) } catch { return [] }
  }
  starts(kind) { return this.lines('starts.jsonl').filter((s) => !kind || s.kind === kind) }
  /** Every living process of this world, by `ps`, not by what the app believes. */
  alive(tag) {
    const mine = new Map(this.lines('pids.jsonl').map((p) => [p.pid, p]))
    for (const s of this.starts()) if (!mine.has(s.pid)) mine.set(s.pid, s)
    const out = execFileSync('ps', ['-axww', '-o', 'pid=,stat=,command='], { encoding: 'utf8', maxBuffer: 1 << 26 })
    return out.split('\n').map((l) => /^\s*(\d+)\s+(\S+)\s+(.*)$/.exec(l))
      .filter((m) => m && !m[2].startsWith('Z') && m[3].includes(this.dir + '/'))
      .map((m) => ({ pid: +m[1], command: m[3], ...(mine.get(+m[1]) ?? {}) }))
      .filter((p) => !tag || p.tag === tag)
  }

  /* ---------- the disk ---------- */
  /** Every path under a folder with its kind and content, links not followed. */
  snapshot(root = this.dir, skip = []) {
    const out = {}
    const walk = (p) => {
      const rel = path.relative(root, p)
      if (skip.some((s) => p === s || p.startsWith(s + '/'))) return
      const st = fs.lstatSync(p)
      if (st.isSymbolicLink()) out[rel] = 'link ' + fs.readlinkSync(p)
      else if (st.isDirectory()) { out[rel] = 'folder'; for (const f of fs.readdirSync(p)) walk(path.join(p, f)) }
      else out[rel] = `file ${st.size} ${st.size < 65536 ? fs.readFileSync(p).toString('base64') : st.mtimeMs}`
    }
    walk(root)
    return out
  }
  /** Files the app writes at any time that are no person's work. */
  get noise() {
    return ['scenario.json', 'pids.jsonl', 'starts.jsonl', 'log.jsonl', 'app.log', 'home/Library', 'home/.config'].map((f) => path.join(this.dir, f))
      .concat(path.join(this.home, 'publik-status.json'))
  }
  session(id, files = {}, meta = {}) {
    const dir = path.join(this.jobs, id)
    fs.mkdirSync(dir, { recursive: true })
    fs.writeFileSync(dir + '/job.json', JSON.stringify({ source: this.dir + '/home/Movies/talk.mp4', status: 'done', error: null, ...meta }))
    for (const [name, body] of Object.entries(files)) {
      fs.mkdirSync(path.dirname(path.join(dir, name)), { recursive: true })
      fs.writeFileSync(path.join(dir, name), body)
    }
    return dir
  }

  async stop() {
    try { this.app.kill('SIGKILL') } catch {}
    this.publik.kill('SIGKILL')
    this.sweep()
    await this.vite.close()
    execFileSync('chmod', ['-R', 'u+rwx', this.dir], { stdio: 'ignore' })
    if (!process.env.STOPTEST_KEEP) fs.rmSync(this.dir, { recursive: true, force: true })
  }
  /** Only for the end of a test: takes away what is left, so one failure does not spoil the next. */
  sweep() {
    for (let i = 0; i < 20; i++) {
      const left = this.alive()
      if (!left.length) return
      for (const p of left) try { process.kill(p.pid, 'SIGKILL') } catch {}
    }
  }
}

/** The session file a finished ingest leaves, so the rail shows a title. */
export const ingest = (title, media) => JSON.stringify({
  stage: 'ingest', schema_version: 1, created_at: 0,
  data: { title, media_path: media, heatmap: null, probe: { duration_sec: 60, width: 1920, height: 1080 } }
})
