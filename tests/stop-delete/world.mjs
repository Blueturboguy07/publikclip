// One small world for the real app: its own home, its own publik (local), its own `uv`.
// The app is the debug build with another bundle id (README.md), so it never meets an
// installed publikclip. Nothing here reads or writes the person's own ~/.publikclip.
import { spawn, execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { fileURLToPath, pathToFileURL } from 'node:url'
import crypto from 'node:crypto'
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

const WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'

function wsFrame(opcode, payload) {
  const buf = Buffer.isBuffer(payload) ? payload : Buffer.from(payload)
  const len = buf.length
  let head
  if (len < 126) {
    head = Buffer.from([0x80 | opcode, len])
  } else if (len < 65536) {
    head = Buffer.alloc(4)
    head[0] = 0x80 | opcode; head[1] = 126; head.writeUInt16BE(len, 2)
  } else {
    head = Buffer.alloc(10)
    head[0] = 0x80 | opcode; head[1] = 127; head.writeBigUInt64BE(BigInt(len), 2)
  }
  return Buffer.concat([head, buf])
}

function attachWs(socket, head, onMessage, onClose) {
  let buf = head?.length ? Buffer.from(head) : Buffer.alloc(0)
  let chunks = []
  socket.setNoDelay(true)
  socket.setTimeout(0)
  socket.setKeepAlive(true, 10_000)
  const ping = setInterval(() => {
    if (!socket.destroyed && socket.writable) {
      try { socket.write(wsFrame(0x9, 'p')) } catch {}
    }
  }, 5_000)
  ping.unref()
  const drain = () => {
    while (buf.length >= 2) {
      const fin = (buf[0] & 0x80) !== 0
      const opcode = buf[0] & 0x0f
      const masked = (buf[1] & 0x80) !== 0
      let len = buf[1] & 0x7f
      let off = 2
      if (len === 126) { if (buf.length < 4) return; len = buf.readUInt16BE(2); off = 4 }
      else if (len === 127) { if (buf.length < 10) return; len = Number(buf.readBigUInt64BE(2)); off = 10 }
      const maskOff = off
      if (masked) off += 4
      if (buf.length < off + len) return
      const data = Buffer.allocUnsafe(len)
      buf.copy(data, 0, off, off + len)
      if (masked) for (let i = 0; i < len; i++) data[i] ^= buf[maskOff + (i & 3)]
      buf = buf.subarray(off + len)
      if (opcode === 0x8) { try { socket.end(wsFrame(0x8, Buffer.alloc(0))) } catch {}; return }
      if (opcode === 0x9) { try { socket.write(wsFrame(0xA, data)) } catch {}; continue }
      if (opcode === 0xA) continue
      if (opcode === 0x1 || opcode === 0x0) {
        if (opcode === 0x1) chunks = [data]
        else if (chunks.length) chunks.push(data)
        if (fin && chunks.length) {
          const text = Buffer.concat(chunks).toString('utf8')
          chunks = []
          onMessage(text)
        }
      }
    }
  }
  socket.on('data', (chunk) => {
    buf = Buffer.concat([buf, chunk])
    drain()
  })
  socket.on('close', () => { clearInterval(ping); onClose() })
  socket.on('error', () => { clearInterval(ping); try { socket.destroy() } catch {} })
  if (buf.length) queueMicrotask(drain)
  return {
    send: (text) => { if (!socket.destroyed) socket.write(wsFrame(0x1, text)) },
    close: () => { clearInterval(ping); try { socket.destroy() } catch {} },
    get open() { return !socket.destroyed && socket.writable }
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
    w.sockets = {}
    w.inFlight = {}
    w.queue = { main: [], gate: [] }
    w.answers = new Map()
    w.seen = { main: 0, gate: 0 }
    w.n = 0
    w.vite = await vite.createServer(config(PORT, (req, res, next) => w.route(req, res, next)))
    await w.vite.listen()
    w.vite.httpServer.on('upgrade', (req, socket, head) => w.upgrade(req, socket, head))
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
    this.app = spawn('/usr/bin/sandbox-exec', ['-p', fence, BINARY, '-ApplePersistenceIgnoreState', 'YES', '-NSAppSleepDisabled', 'YES'], { env: this.env, stdio: ['ignore', this.log, this.log] })
    this.exited = null
    this.gone = new Promise((r) => this.app.on('exit', (code, sig) => { this.exited = { code, sig }; r(this.exited) }))
    const before = this.seen.main
    await until('the main window opens', () => this.seen.main > before || this.exited, 60_000)
    if (this.exited) throw new Error('the app ended at start: ' + fs.readFileSync(this.dir + '/app.log', 'utf8').slice(-800))
    await until('the page shows', () => this.page(() => !!document.querySelector('.studio, .onboarding, main, button')), 30_000)
  }

  /* ---------- the page ---------- */
  route(_req, _res, next) { next() }

  upgrade(req, socket, head) {
    const url = new URL(req.url, 'http://x')
    if (url.pathname !== '/__driver_ws') return
    const key = req.headers['sec-websocket-key']
    if (!key) { socket.destroy(); return }
    const accept = crypto.createHash('sha1').update(key + WS_GUID).digest('base64')
    socket.write(
      'HTTP/1.1 101 Switching Protocols\r\n' +
      'Upgrade: websocket\r\n' +
      'Connection: Upgrade\r\n' +
      `Sec-WebSocket-Accept: ${accept}\r\n\r\n`
    )
    const page = url.searchParams.get('page') ?? 'main'
    const isBoot = url.searchParams.get('boot') === '1'
    if (this.sockets[page]) this.sockets[page].close()
    const conn = attachWs(
      socket,
      head,
      (text) => {
        const { id, value, error } = JSON.parse(text)
        if (this.inFlight[page]?.id === id) this.inFlight[page] = null
        const a = this.answers.get(id)
        this.answers.delete(id)
        error === undefined ? a?.yes(value) : a?.no(new Error('in the page: ' + error))
        this.flush(page)
      },
      () => {
        if (this.sockets[page] === conn) this.sockets[page] = null
      }
    )
    this.sockets[page] = conn
    if (isBoot) this.seen[page] = (this.seen[page] ?? 0) + 1
    if (this.inFlight[page]) {
      const lost = this.inFlight[page]
      this.inFlight[page] = null
      if (this.answers.has(lost.id)) this.queue[page].unshift(lost.raw)
    }
    this.flush(page)
  }

  flush(page) {
    const conn = this.sockets[page]
    if (!conn || !conn.open || this.inFlight[page] || !this.queue[page].length) return
    const raw = this.queue[page].shift()
    const { id } = JSON.parse(raw)
    this.inFlight[page] = { id, raw }
    conn.send(raw)
  }

  /** Runs a function in the app's page and gives its value. */
  page(fn, ...args) {
    if (this.exited) return Promise.reject(new Error('the app is gone'))
    const id = ++this.n
    const code = `(${fn})(...${JSON.stringify(args)})`
    return new Promise((yes, no) => {
      const timer = setTimeout(() => {
        if (this.inFlight.main?.id === id) this.inFlight.main = null
        this.answers.delete(id)
        no(new Error('the page did not answer in 60 s: ' + code.slice(0, 200)))
      }, 60_000)
      this.answers.set(id, { yes: (v) => { clearTimeout(timer); yes(v) }, no: (e) => { clearTimeout(timer); no(e) } })
      this.gone.then(() => { clearTimeout(timer); no(new Error('the app is gone')) })
      this.queue.main.push(JSON.stringify({ id, code }))
      this.flush('main')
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
      const box = document.querySelector('.ed-source-row input, .input-row input')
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
