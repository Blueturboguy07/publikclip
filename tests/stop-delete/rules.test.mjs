// STOP-1 to 4 and 6, DEL-1 to 4 of docs/INVARIANTS.md, each with generated input and a fixed
// seed, against the real app: its real commands start, stop and delete; `ps` and the disk judge.
import { test, before, after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { World, dice, sleep, until, ingest } from './world.mjs'

let w
before(async () => { w = await World.start() }, { timeout: 120_000 })
after(() => w?.stop())
afterEach(async () => {
  await w.call('cancel_run')
  w.sweep()
  await sleep(150)
  for (const f of ['pids.jsonl', 'starts.jsonl', 'log.jsonl']) fs.rmSync(path.join(w.dir, f), { force: true })
  fs.rmSync(w.jobs, { recursive: true, force: true })
  fs.mkdirSync(w.jobs)
  await w.forget()
})

/** A tree of processes as yt-dlp, ffmpeg and Python workers make them, some of them rude. */
function tree(d, depth = 0, polite = false) {
  const node = {}
  if (!polite && d.chance(0.2)) node.ignore_term = true
  if (!polite && d.chance(0.2)) node.breeds = true
  if (depth && d.chance(0.25)) node.orphan = true
  if (depth < 3) node.children = Array.from({ length: d.int(0, depth ? 2 : 3) }, () => tree(d, depth + 1, polite))
  return node
}
const size = (t) => 1 + (t.children ?? []).reduce((n, c) => n + size(c), 0)
const oldId = (n) => `20261201-1010${String(n).padStart(2, '0')}-abc${String(n).padStart(3, '0')}`

test('STOP-1: after a cancel nothing of any run is alive', async () => {
  const d = dice(101)
  for (let i = 0; i < 24; i++) {
    const plan = { run: { tree: tree(d), then: 'asr' }, resume: { tree: tree(d), then: 'events' } }
    w.scenario(plan)
    const kinds = d.pick([['run'], ['resume'], ['run', 'resume'], ['run', 'run']])
    for (const [n, kind] of kinds.entries()) {
      if (kind === 'run') await w.call('run_job', { source: `/movies/${i}.mp4`, llm: 'publik', captions: 'classic' })
      else { w.session(oldId(n)); await w.call('resume_job', { jobId: oldId(n), llm: 'publik' }) }
    }
    // sometimes in the middle of the start, sometimes with the whole tree at work
    if (d.chance(0.6)) {
      const want = kinds.reduce((n, k) => n + size(plan[k].tree), 0)
      await until('the tree works', () => w.alive().length >= want)
    } else await sleep(d.int(0, 400))
    const r = await w.call('cancel_run')
    const left = w.alive()
    assert.ok(r.ok, `case ${i}: ${r.error}`)
    assert.deepEqual(left, [], `case ${i}: alive after the cancel returned, plan ${JSON.stringify(plan)}`)
    await sleep(250)
    assert.deepEqual(w.alive(), [], `case ${i}: something came back`)
  }
})

test('STOP-2: a cancel leaves a clip edit and a download alone, and they finish', async () => {
  const d = dice(202)
  for (let i = 0; i < 8; i++) {
    await w.forget()
    const id = oldId(i)
    w.session(id)
    w.scenario({
      run: { tree: tree(d) },
      'render-clip': { tree: tree(d, 1, true), seconds: 6 },
      bootstrap: { tree: tree(d, 1, true), seconds: 6 }
    })
    const beside = d.pick([['edit'], ['pack'], ['edit', 'pack'], ['pack', 'edit', 'edit']])
    const runFirst = d.chance(0.5)
    const run = () => w.call('run_job', { source: '/movies/a.mp4', llm: 'publik', captions: 'classic' })
    if (runFirst) await run()
    for (const b of beside) {
      if (b === 'edit') await w.call('run_edit_render', { jobId: id, clip: 1 })
      else await w.call('run_audio_bootstrap')
    }
    if (!runFirst) await run()
    await until('all of them work', () => w.starts().length >= beside.length + 1 && w.starts().every((s) => w.alive(s.tag).length))
    await sleep(d.int(0, 300))
    const others = w.starts().filter((s) => s.kind !== 'run')
    const count = Object.fromEntries(others.map((s) => [s.tag, w.alive(s.tag).length]))
    const r = await w.call('cancel_run')
    assert.ok(r.ok, r.error)
    assert.equal(w.alive().filter((p) => p.kind === 'run').length, 0, `case ${i}: the run is still there`)
    for (const s of others) assert.equal(w.alive(s.tag).length, count[s.tag], `case ${i}: ${s.kind} lost a process`)
    await until('they finish by themselves', async () => (await w.events()).filter((e) => e.event === 'result' && e.ok).length === others.length, 15_000)
    const hit = w.lines('log.jsonl').filter((l) => l.what === 'signal' && !l.tag.startsWith('run-'))
    assert.deepEqual(hit, [], `case ${i}: a signal reached work beside the run`)
    fs.rmSync(path.join(w.dir, 'starts.jsonl'))
    fs.rmSync(path.join(w.dir, 'pids.jsonl'))
  }
})

test('STOP-3: a cancel right after CUT IT or resume never misses the run', async () => {
  const d = dice(303)
  w.session(oldId(1))
  for (let i = 0; i < 40; i++) {
    w.scenario({ run: { before_job: d.pick([0, 0, 0.3]) }, resume: {} })
    const resume = d.chance(0.4)
    // both calls from the page in one go, as fast as fingers and faster
    const wait = d.pick([0, 0, 0, 1, 3, 8, 20, 45, 90, 160])
    const r = await w.page(async (resume, id, wait) => {
      if (resume) await window.__realInvoke('resume_job', { jobId: id, llm: 'publik' })
      else await window.__realInvoke('run_job', { source: '/movies/a.mp4', llm: 'publik', captions: 'classic' })
      if (wait) await new Promise((r) => setTimeout(r, wait))
      try { await window.__realInvoke('cancel_run'); return null } catch (e) { return String(e) }
    }, resume, oldId(1), wait)
    assert.equal(r, null)
    assert.deepEqual(w.alive(), [], `case ${i}: the run lives, cancel came ${wait} ms after the start`)
    await sleep(200)
    assert.deepEqual(w.alive(), [], `case ${i}: the run began after its cancel`)
  }
})

test('STOP-4: a stop is never reported as an unexpected end, a crash always is', async () => {
  const d = dice(404)
  for (let i = 0; i < 16; i++) {
    await w.forget()
    const crash = d.chance(0.4)
    w.scenario({ run: { die: crash, tree: crash ? {} : tree(d), before_job: d.pick([0, 0.1]) } })
    const seen = w.starts().length
    await w.call('run_job', { source: '/movies/a.mp4', llm: 'publik', captions: 'classic' })
    if (crash) {
      await until('the crash is told', async () => (await w.events()).some((e) => e.event === 'exited'))
      continue
    }
    if (d.chance(0.7)) await until('the run started', () => w.starts().length > seen)
    await sleep(d.int(0, 200))
    const r = await w.call('cancel_run')
    assert.ok(r.ok, r.error)
    await sleep(400)
    const alarms = (await w.events()).filter((e) => e.event === 'exited' || (e.event === 'result' && !e.ok))
    assert.deepEqual(alarms, [], `case ${i}: a false alarm`)
  }
})

test('STOP-6: a cancel ends in time, also when every process refuses to go', async () => {
  const d = dice(606)
  const rude = (depth) => ({ ignore_term: true, children: depth ? Array.from({ length: d.int(1, 3) }, () => rude(depth - 1)) : [] })
  for (let i = 0; i < 6; i++) {
    const t = rude(d.int(0, 2))
    w.scenario({ run: { tree: t } })
    await w.call('run_job', { source: '/movies/a.mp4', llm: 'publik', captions: 'classic' })
    await until('the tree works', () => w.alive().length >= size(t))
    const r = await w.call('cancel_run')
    // 12 s, and 2 s for the kill command on a busy computer
    assert.ok(r.t1 - r.t0 <= 14_000, `case ${i}: ${r.t1 - r.t0} ms`)
    assert.ok(r.ok ? w.alive().length === 0 : w.alive().length > 0, `case ${i}: said ok=${r.ok} with ${w.alive().length} alive`)
  }
  // nothing to stop is no fault
  assert.ok((await w.call('cancel_run')).ok)
})

test('the fence of these tests holds: the app cannot delete outside its world', async () => {
  // the same fence, a tool in place of the app, a file outside the world
  const outside = fs.mkdtempSync(path.join(os.homedir(), '.stopdel-fence-'))
  try {
    fs.writeFileSync(outside + '/keep', 'x')
    const args = w.app.spawnargs.slice(1, 3)
    assert.throws(() => execFileSync('/usr/bin/sandbox-exec', [...args, '/bin/rm', '-rf', outside + '/keep'], { stdio: 'ignore' }))
    assert.ok(fs.existsSync(outside + '/keep'))
  } finally { fs.rmSync(outside, { recursive: true, force: true }) }
})

test('DEL-1: a delete with a name that is not one real session folder is refused and deletes nothing', async () => {
  const d = dice(1001)
  const real = oldId(1)
  w.session(real, { 'clips/clip_01.mp4': 'clip', 'ingest.json': ingest('Talk', '/x.mp4') })
  w.session(oldId(2), { 'clips/clip_01.mp4': 'clip 2' })
  fs.writeFileSync(w.jobs + '/notes.txt', 'a file, not a session')
  fs.symlinkSync(path.join(w.jobs, real), w.jobs + '/link-to-session')
  fs.symlinkSync(w.dir + '/home/Movies', w.jobs + '/link-to-movies')
  fs.symlinkSync('/nowhere/at/all', w.jobs + '/dangling')
  fs.symlinkSync('.', w.jobs + '/link-to-jobs')
  fs.writeFileSync(w.dir + '/home/Movies/talk.mp4', 'the source')
  fs.mkdirSync(w.home + '/models/hf', { recursive: true })
  fs.writeFileSync(w.home + '/models/hf/model.bin', 'model')
  const fixed = [
    '', '.', '..', '/', '\\', '../models', '..\\models', '../jobs/' + real, './' + real, real + '/', real + '/.', real + '/..', real + '/clips',
    real + '/../' + oldId(2), w.jobs + '/' + real, w.home, w.dir + '/home/Movies', '~', '~/Movies', 'notes.txt', 'link-to-session', 'link-to-session/',
    'link-to-movies', 'dangling', 'link-to-jobs', 'nobody-knows-this', ' ', real + ' ', ' ' + real, real + '\0', '*', '20261201*', '-rf', 'jobs',
    'a'.repeat(300), '../'.repeat(12) + 'tmp', '\u2024\u2024', '%2e%2e', 'C:\\', '//' + real, real + '\n'
  ]
  const bits = ['', '.', '..', '/', '\\', real, 'clips', 'models', 'link-to-movies', '~', ' ', 'x', ':', '\0', '\n']
  const cases = [...fixed]
  while (cases.length < 140) {
    const made = Array.from({ length: d.int(1, 5) }, () => d.pick(bits)).join(d.pick(['', '/', '\\']))
    if (made !== real && made !== oldId(2)) cases.push(made)
  }
  const first = w.snapshot(w.dir, w.noise)
  for (const id of cases) {
    const r = await w.call('delete_job', { jobId: id })
    assert.deepEqual(w.snapshot(w.dir, w.noise), first, `delete of ${JSON.stringify(id)} changed the disk`)
    assert.equal(r.ok, false, `delete of ${JSON.stringify(id)} said it worked`)
    assert.ok(r.error.length > 3, 'and says why')
  }
})

/** A session folder as years of use make it: deep, odd names, links in every direction. */
function fill(d, dir, targets) {
  const names = ['clips', 'clip_01.mp4', 'média ✂︎.mp4', '-rf', 'a b', 'new\nline', '.hidden', "it's", 'x'.repeat(200), '*', 'thumbs']
  const folders = [dir]
  for (let i = 0, n = d.pick([0, 1, 12, 60]); i < n; i++) {
    const at = path.join(d.pick(folders), `${i}-${d.pick(names)}`)
    if (Buffer.byteLength(at) > 900) continue
    const what = d.next()
    if (what < 0.25) { fs.mkdirSync(at); folders.push(at) }
    else if (what < 0.55) fs.symlinkSync(d.pick(targets), at)
    else if (what < 0.65) fs.linkSync(targets[0], at) // the same file under a second name
    else fs.writeFileSync(at, 'x'.repeat(d.pick([0, 10, 5000])), { mode: d.pick([0o644, 0o444, 0o000]) })
  }
}

test('DEL-2: a delete takes away nothing outside the session, links or not', async () => {
  const d = dice(1002)
  const movie = w.dir + '/home/Movies/talk.mp4'
  fs.writeFileSync(movie, 'the source video')
  fs.writeFileSync(w.dir + '/home/Downloads/clip_01.mp4', 'a saved clip')
  fs.mkdirSync(w.home + '/models/hf', { recursive: true })
  fs.writeFileSync(w.home + '/models/hf/model.bin', 'model')
  w.session(oldId(99), { 'clips/clip_01.mp4': 'another session' })
  const targets = [
    movie, w.dir + '/home/Movies', w.dir + '/home/Downloads', w.home + '/models', w.home + '/models/hf/model.bin', w.home,
    path.join(w.jobs, oldId(99)), '../' + oldId(99), '..', '.', '/nowhere', w.dir + '/home/Downloads/clip_01.mp4'
  ]
  for (let i = 0; i < 30; i++) {
    const id = oldId(i)
    const before = w.snapshot(w.dir, w.noise)
    fill(d, w.session(id), targets)
    const r = await w.call('delete_job', { jobId: id })
    assert.ok(r.ok, `case ${i}: ${r.error}`)
    assert.deepEqual(w.snapshot(w.dir, w.noise), before, `case ${i}: the rest of the disk changed`)
  }
})

test('DEL-3: a delete that says yes left no file and no process of the session', async () => {
  const d = dice(1003)
  const movie = w.dir + '/home/Movies/talk.mp4'
  for (let i = 0; i < 16; i++) {
    const id = oldId(i)
    const other = oldId(50 + i)
    w.session(other)
    fill(d, w.session(id), [movie, '..', '/nowhere'])
    w.scenario({ resume: { tree: tree(d) }, 'render-clip': { tree: tree(d, 1) } })
    const work = d.pick([[], ['resume'], ['edit'], ['resume', 'edit'], ['edit', 'edit']])
    for (const k of work) {
      if (k === 'resume') await w.call('resume_job', { jobId: id, llm: 'publik' })
      else await w.call('run_edit_render', { jobId: id, clip: d.int(1, 9) })
    }
    // the edit of another session works beside it and must stay
    const beside = d.chance(0.5)
    if (beside) await w.call('run_edit_render', { jobId: other, clip: 1 })
    if (d.chance(0.7)) await until('they work', () => w.starts().length >= work.length + (beside ? 1 : 0))
    await sleep(d.int(0, 200))
    const r = await w.call('delete_job', { jobId: id })
    assert.ok(r.ok, `case ${i}: ${r.error}`)
    assert.deepEqual(w.alive().filter((p) => p.job === id), [], `case ${i}: work of the session is alive`)
    await sleep(300)
    assert.equal(fs.lstatSync(path.join(w.jobs, id), { throwIfNoEntry: false }), undefined, `case ${i}: the folder is there (again)`)
    if (beside) assert.ok(w.starts().some((s) => s.args.includes(other) && w.alive(s.tag).length), `case ${i}: the other session's edit was stopped`)
    assert.ok(fs.existsSync(path.join(w.jobs, other)))
    w.sweep()
    for (const f of ['pids.jsonl', 'starts.jsonl']) fs.rmSync(path.join(w.dir, f), { force: true })
  }
})

test('DEL-4: every process of the session has ended before the first file goes', async () => {
  const d = dice(1004)
  for (let i = 0; i < 14; i++) {
    const id = oldId(i)
    const many = Object.fromEntries(Array.from({ length: d.pick([1, 50, 400]) }, (_, n) => [`frames/${n}.jpg`, 'x'.repeat(100)]))
    w.session(id, many)
    const t = tree(d)
    w.scenario({ resume: { tree: t }, 'render-clip': { tree: t } })
    if (d.chance(0.6)) await w.call('resume_job', { jobId: id, llm: 'publik' })
    else await w.call('run_edit_render', { jobId: id, clip: 1 })
    await until('the tree works', () => w.alive().length >= size(t))
    // the folder is watched from outside: the first missing file is the start of the delete
    const watch = execWatch(id, Object.keys(many))
    const r = await w.call('delete_job', { jobId: id })
    assert.ok(r.ok, r.error)
    const seen = await watch
    assert.deepEqual(seen.aliveAtFirstLoss, [], `case ${i}: files went while these still worked`)
    // and no process ever found its folder gone
    assert.deepEqual(w.lines('log.jsonl').filter((l) => l.what === 'homeless'), [], `case ${i}`)
  }
})

/** Looks at the folder again and again; at the first loss it asks ps who still lives. */
async function execWatch(id, names) {
  const dir = path.join(w.jobs, id)
  const files = names.concat('job.json').map((n) => path.join(dir, n))
  for (;;) {
    if (!files.every((f) => fs.existsSync(f))) return { aliveAtFirstLoss: w.alive() }
    await sleep(1)
  }
}

test('a folder that cannot be removed is told, not hidden', async () => {
  const dir = w.session(oldId(1), { 'locked/clip.mp4': 'x' })
  execFileSync('chflags', ['uchg', dir + '/locked/clip.mp4'])
  try {
    const r = await w.call('delete_job', { jobId: oldId(1) })
    assert.equal(r.ok, false, 'said yes while a file is still there')
    assert.ok(fs.existsSync(dir + '/locked/clip.mp4'))
  } finally { execFileSync('chflags', ['nouchg', dir + '/locked/clip.mp4']) }
  assert.ok((await w.call('delete_job', { jobId: oldId(1) })).ok, 'and works when the lock is gone')
})
