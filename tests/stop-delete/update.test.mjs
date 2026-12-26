// STOP-8 of docs/INVARIANTS.md for an update: "Restart and Install" while the app works.
// On Windows the updater starts the installer and ends the process at once (std::process::exit),
// so the app hears nothing of its own end. Here the real app runs that same path on a Mac
// (build_as_windows.mjs); the installer is a small program that looks, in its first moment, which
// of the app's processes still live. What this cannot show: taskkill, files in use, NSIS.
import { test, before, after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import { FEED_PORT } from './build_as_windows.mjs'

const app = process.env.STOPTEST_APP_AS_WINDOWS
const skip = app && fs.existsSync(app) ? false : 'set STOPTEST_APP_AS_WINDOWS to the app that build_as_windows.mjs makes'
process.env.STOPTEST_APP = app // this file runs in a process of its own
const { World, dice, sleep, until } = skip ? {} : await import('./world.mjs')

const INSTALLER = `#!/usr/bin/env python3
import ctypes, json, os, sys
desk = os.path.dirname(os.path.abspath(sys.argv[0]))
world = open(os.path.join(desk, "world")).read()
rows = {}
for name in ("starts.jsonl", "pids.jsonl"):
    try:
        for line in open(os.path.join(world, name)):
            row = json.loads(line)
            rows[row["pid"]] = row
    except OSError:
        pass
# The system knows the program of a living process; one that has ended and only waits for its
# parent has none. (ps does not start inside the fence that world.mjs puts around the app.)
libc, room = ctypes.CDLL(None), ctypes.create_string_buffer(4096)
alive = [row for pid, row in rows.items() if libc.proc_pidpath(pid, room, 4096) > 0]
with open(os.path.join(desk, "installer.json"), "w") as f:
    f.write(json.dumps(dict(known=len(rows), alive=alive)) + "\\n")
`

let w, feed, desk
before(async () => {
  if (skip) return
  feed = http.createServer((req, res) => {
    if (req.url !== '/latest.json') return res.end('the new version')
    const target = process.arch === 'arm64' ? 'darwin-aarch64' : 'darwin-x86_64'
    res.setHeader('content-type', 'application/json')
    res.end(JSON.stringify({ version: '99.0.0', platforms: { [target]: { signature: 'none', url: `http://127.0.0.1:${FEED_PORT}/new` } } }))
  }).listen(FEED_PORT, '127.0.0.1')
  await new Promise((r) => feed.once('listening', r))
})
after(() => feed?.close())
afterEach(async () => {
  await w?.stop()
  w = null
  // an app that restarted itself is a new process of the test's own build
  for (const pid of ours()) try { process.kill(pid, 'SIGKILL') } catch {}
  if (desk) fs.rmSync(desk, { recursive: true, force: true })
})

const ours = () => execFileSync('ps', ['-axww', '-o', 'pid=,command='], { encoding: 'utf8', maxBuffer: 1 << 26 }).split('\n')
  .map((l) => /^\s*(\d+)\s+(\S+)/.exec(l)).filter((m) => m && m[2] === app).map((m) => +m[1])
const file = (name) => path.join(desk, name)
const read = (name) => { try { return fs.readFileSync(file(name), 'utf8') } catch { return '' } }

/** The real app; 10 s after its start it looks for an update, finds one and asks. */
async function open({ installer }) {
  desk = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), 'stopdel-desk-'))
  fs.writeFileSync(file('installer'), INSTALLER, { mode: 0o755 })
  w = await World.start({ env: { PUBLIK_NO_AUTO_UPDATE: '0', STOPTEST_DIALOGS: desk, ...(installer ? { STOPTEST_INSTALLER: file('installer') } : {}) } })
  fs.writeFileSync(file('world'), w.dir)
}
const question = () => until('the app asks about the update', () => /\bupdate\b[\s\S]*Later/.test(read('asked')) && read('asked'), 60_000)
const answer = (button) => { fs.writeFileSync(file('answer.tmp'), button); fs.renameSync(file('answer.tmp'), file('answer')) }

/** A tree of processes as yt-dlp, ffmpeg and Python workers make them, some of them rude. */
function tree(d, depth = 0) {
  const node = {}
  if (d.chance(0.25)) node.ignore_term = true
  if (d.chance(0.2)) node.breeds = true
  if (depth && d.chance(0.25)) node.orphan = true
  if (depth < 2) node.children = Array.from({ length: d.int(depth ? 0 : 1, 2) }, () => tree(d, depth + 1))
  return node
}
const size = (t) => 1 + (t.children ?? []).reduce((n, c) => n + size(c), 0)
const OTHER = '20261201-101001-abc001'

/** Starts a run and, for some people, a clip edit and a download beside it. */
async function work(d, beside) {
  const plan = { run: { finish_steps: ['ingest'], then: 'asr', tree: tree(d), seconds: 240 } }
  for (const kind of beside) plan[kind] = { tree: tree(d), seconds: 240 }
  w.scenario(plan)
  w.session(OTHER, {}, { source: '/other.mp4' })
  await w.call('run_job', { source: '/movies/a.mp4', llm: 'publik', captions: 'classic' })
  if (beside.includes('render-clip')) await w.call('run_edit_render', { jobId: OTHER, clip: 1 })
  if (beside.includes('bootstrap')) await w.call('run_audio_bootstrap')
  const want = Object.values(plan).reduce((n, p) => n + size(p.tree), 0)
  await until('all of it works', () => w.alive().length >= want)
}

for (const [i, beside] of [[], ['render-clip'], ['bootstrap'], ['render-clip', 'bootstrap']].entries()) {
  test(`STOP-8: "Restart and Install" during a run${beside.map((b) => ' and ' + b).join('')}: no work lives when the installer starts`, { skip, timeout: 240_000 }, async () => {
    const d = dice(800 + i)
    await open({ installer: true })
    await work(d, beside)
    assert.match(await question(), /Restart and Install/, 'the question of Windows')
    assert.ok(w.alive().length > 0, 'nothing stops before the answer')
    await sleep(d.int(0, 300))
    answer('Restart and Install')
    await Promise.race([w.gone, sleep(60_000)])
    assert.ok(w.exited, 'the app ended for the installer')
    const seen = JSON.parse(await until('the installer looked', () => read('installer.json').endsWith('\n') && read('installer.json')))
    assert.ok(seen.known > 1, 'the installer knows what the app had started')
    assert.deepEqual(seen.alive.map((p) => p.tag), [], 'the installer replaces files while these still work')
    await sleep(500)
    assert.deepEqual(w.alive().map((p) => p.tag), [], 'work goes on with no app')
    // the new version opens: it knows of no run, and nothing works behind its back
    w.exited = null
    await w.open()
    assert.equal(await w.has(/CANCEL/), 0)
    assert.match(await w.text(), /not finished.*resume/i, 'the stopped session can go on')
    assert.deepEqual(w.alive(), [])
  })
}

test('STOP-8: an update that ends with a restart of the app itself (as on a Mac) stops the work too', { skip, timeout: 240_000 }, async () => {
  await open({ installer: false })
  await work(dice(810), ['render-clip'])
  await question()
  const [first, old] = [w.seen.main, w.alive().map((p) => p.pid)]
  answer('Restart and Install')
  await Promise.race([w.gone, sleep(60_000)])
  assert.ok(w.exited, 'the app ended')
  await until('the app is open again', () => w.seen.main > first, 60_000)
  assert.deepEqual(w.alive().filter((p) => old.includes(p.pid)).map((p) => p.tag), [], 'work of the old app goes on beside the new one')
})

test('STOP-2: "Later" changes nothing for the run', { skip, timeout: 240_000 }, async () => {
  await open({ installer: true })
  await work(dice(820), ['render-clip'])
  await question()
  const before = w.starts().map((s) => s.tag).sort()
  answer('Later')
  await sleep(3000)
  assert.equal(w.exited, null)
  assert.deepEqual([...new Set(w.alive().map((p) => p.tag))].sort(), before)
  assert.deepEqual(w.lines('log.jsonl').filter((l) => l.what === 'signal'), [])
  assert.equal(read('installer.json'), '')
})
