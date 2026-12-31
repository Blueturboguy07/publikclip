// A person at the real page of the real app: CUT IT, CANCEL, the x of a session, Quit, the keys.
// DEL-5 of docs/INVARIANTS.md is here, with generated input and a fixed seed.
import { test, beforeEach, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import { World, dice, sleep, until, ingest } from './world.mjs'

let w
let opts = {}
beforeEach(async () => { w = await World.start(opts) }, { timeout: 120_000 })
afterEach(async () => { await w?.stop(); w = null })

const MOVIE = () => w.dir + '/home/Movies/talk.mp4'
const ID = (n) => `20261201-1010${String(n).padStart(2, '0')}-abc${String(n).padStart(3, '0')}`
const STAGES = ['ingest', 'asr', 'diarize', 'events', 'candidates', 'score', 'camera', 'render']

const rows = () => w.page(() => {
  window.__button(/^Show all/i)[0]?.click()
  return [...document.querySelectorAll('.ed-job-item')].map((r) => ({
    title: r.querySelector('.ed-job-title')?.innerText,
    hint: r.querySelector('.ed-state')?.innerText,
    x: [...r.querySelectorAll('button')].filter((b) => /^delete/i.test(b.getAttribute('aria-label') ?? '')).length
  }))
})
/** The new session shows its id until the rail is read again after INGEST; both are "My talk". */
const row = async (title) => {
  const all = await rows()
  return all.find((r) => r.title === title) ??
    (title === 'My talk' ? all.find((r) => /^\d{8}-\d{6}-/.test(r.title) && !r.title.includes('-abc')) : undefined)
}
const openRow = async (title) => w.page((title) => {
  window.__button(/^Show all/i)[0]?.click()
  ;[...document.querySelectorAll('.ed-job-item')].find((r) => r.innerText.includes(title)).querySelector('.ed-job-row').click()
}, (await row(title)).title)
const pressX = async (title) => w.page((title) => {
  window.__button(/^Show all/i)[0]?.click()
  const r = [...document.querySelectorAll('.ed-job-item')].find((r) => r.querySelector('.ed-job-title')?.textContent === title)
  ;[...r.querySelectorAll('button')].find((b) => /^delete/i.test(b.getAttribute('aria-label') ?? '')).click()
}, (await row(title)).title)
/** The system's question: remembered, and answered with one of its own buttons. */
const answerWith = (which) => w.page((which) => {
  window.__asked = []
  window.__answers['plugin:dialog|message'] = async (q) => {
    window.__asked.push(q)
    const labels = typeof q.buttons === 'object' ? Object.values(q.buttons).flat() : [String(q.buttons)]
    if (which === 'closed') return 'Cancel'
    return labels.find((l) => new RegExp('^' + which, 'i').test(l)) ?? labels[0]
  }
}, which)
const asked = () => w.page(() => window.__asked)
const cutIt = async (source = MOVIE()) => {
  await w.source(source)
  await until('CUT IT can be pressed', () => w.page(() => window.__button(/Make clips/i)[0]?.disabled === false))
  await w.click(/Make clips/)
}
const idle = () => until('the page is idle', async () => (await w.has(/CHOOSE FILE/)) && (await w.has(/Make clips/)) && !(await w.has(/CANCEL/)))

/** The place of a button in its row: which row, and how many things stand before it. */
function place$(label) {
  const b = window.__button(new RegExp(label, 'i'))[0]
  return b.parentElement.className + ' ' + [...b.parentElement.children].indexOf(b)
}

test('CANCEL stands where CHOOSE FILE was and works at every step', async () => {
  assert.equal(await w.has('CANCEL'), 0)
  for (const [n, stage] of STAGES.entries()) {
    w.scenario({ run: { finish_steps: STAGES.slice(0, n).filter((s) => s !== 'score' && s !== 'render'), then: stage, tree: { children: [{}, {}] } } })
    const place = await w.page(place$, 'CHOOSE FILE')
    await cutIt(w.dir + `/home/Movies/${stage}.mp4`)
    await until(stage + ' works', async () => (await w.events()).some((e) => e.stage === stage))
    assert.equal(await w.has('CANCEL'), 1, stage)
    assert.equal(await w.has(/CHOOSE FILE/), 0, stage)
    assert.equal(await w.page(place$, 'CANCEL'), place, 'the same place in the row')
    await w.click('CANCEL')
    await idle()
    assert.deepEqual(w.alive(), [], stage)
    assert.doesNotMatch(await w.text(), /unexpected|stopped at|went wrong/i, stage)
    await w.forget()
  }
})

test('CANCEL works right after CUT IT and in the first-run install, before there is a session', async () => {
  w.scenario({ run: { before_job: 30 } })
  for (const wait of [0, 0, 50, 400]) {
    await cutIt()
    await until('CANCEL shows', () => w.has('CANCEL'), 3000)
    await sleep(wait)
    await w.click('CANCEL')
    await idle()
    await sleep(200)
    assert.deepEqual(w.alive(), [])
    assert.doesNotMatch(await w.text(), /unexpected/i)
  }
  assert.deepEqual(fs.readdirSync(w.jobs), [])
})

test('the button says CANCELLING until the run is really gone, then a new run starts at once and ends well', async () => {
  w.scenario({ run: { tree: { ignore_term: true, children: [{ ignore_term: true }] } } })
  await cutIt()
  await until('it works', () => w.alive().length === 2)
  await w.click('CANCEL')
  // an impatient person presses on
  await w.page(() => { for (let i = 0; i < 5; i++) window.__button(/CANCEL/i)[0]?.click() })
  let sawCancelling = 0
  for (;;) {
    const aliveBefore = w.alive().length
    const text = await w.text()
    if (/CHOOSE FILE/.test(text)) { assert.equal(w.alive().length, 0, 'idle while the run lives'); break }
    assert.match(text, /CANCELLING/)
    if (aliveBefore) sawCancelling++
    assert.ok(sawCancelling < 400)
    await sleep(20)
  }
  assert.ok(sawCancelling > 0)
  assert.equal((await w.calls('cancel_run')).length, 1, 'one press, one cancel')
  w.scenario({ run: { finish_steps: ['ingest'], seconds: 0.5 } })
  await w.forget()
  await cutIt(w.dir + '/home/Movies/second.mp4')
  await until('the new run ends', async () => (await w.events()).some((e) => e.event === 'result' && e.ok))
})

test('a run that cannot be stopped: a message says so, and the run stays on the screen', async () => {
  w.scenario({ run: { then: 'asr', finish_steps: ['ingest'], tree: {} } })
  await answerWith('ok')
  await w.page(() => { window.__answers.cancel_run = async () => { throw 'The run could not be stopped.' } })
  await cutIt()
  await until('it works', () => w.alive().length === 1)
  await w.click('CANCEL')
  await until('a message', async () => (await asked()).length || /could not be stopped/i.test(await w.text()))
  await sleep(200)
  assert.equal(await w.has('CANCEL'), 1, 'CANCEL is there for the next try')
  assert.equal(await w.has(/CHOOSE FILE/), 0)
  assert.match((await row('My talk')).hint, /working/)
  // the next try is the real one
  await w.page(() => { delete window.__answers.cancel_run })
  await w.click('CANCEL')
  await idle()
  assert.deepEqual(w.alive(), [])
})

test('CANCEL in the moment the run ends or crashes leaves an idle page', async () => {
  const d = dice(77)
  for (let i = 0; i < 12; i++) {
    const crash = d.chance(0.5)
    w.scenario({ run: crash ? { before_job: 0.3, die: true } : { before_job: 0.1, seconds: 0.2 } })
    await cutIt(w.dir + `/home/Movies/${i}.mp4`)
    await sleep(d.int(150, 450))
    await w.page(() => window.__button('CANCEL')[0]?.click())
    await until('not running', async () => !(await w.has(/CANCEL/)))
    assert.deepEqual(w.alive(), [])
    await w.page(() => { [...document.querySelectorAll('button')].find((b) => /^(back|← |studio|new)/i.test(b.innerText))?.click() })
    if (!(await w.has(/CUT IT/))) { await w.stop(); w = await World.start() } // a finished run opened its clips
  }
})

test('a cancelled session says "not finished, resume"; a click continues it, and CUT IT on the same video too', async () => {
  w.scenario({ run: { finish_steps: ['ingest'], then: 'asr', tree: {} }, resume: { then: 'asr', tree: {} } })
  await cutIt()
  await until('it works', async () => (await w.events()).some((e) => e.stage === 'asr'))
  await w.click('CANCEL')
  await idle()
  const [id] = fs.readdirSync(w.jobs)
  assert.match((await row('My talk')).hint, /not finished.*resume/i)
  await openRow('My talk')
  await until('it goes on', () => w.starts('resume').length === 1)
  assert.equal(w.starts('resume')[0].args[1], id)
  assert.match((await row('My talk')).hint, /working/)
  await w.click('CANCEL')
  await idle()
  await cutIt()
  await until('it goes on again', () => w.starts().length === 3)
  await sleep(300)
  assert.deepEqual(fs.readdirSync(w.jobs), [id], 'no second session for the same video')
  assert.equal(w.starts()[2].args.includes(id), true, 'the same session')
})

test('a stopped session does not say working while another one runs, also after a crash of the app', async () => {
  w.scenario({ run: { finish_steps: ['ingest'], then: 'asr', tree: {} }, resume: { then: 'asr' } })
  const old = w.session(ID(1), { 'ingest.json': ingest('Old talk', '/old.mp4') }, { source: '/old.mp4', status: 'running' })
  await cutIt()
  await until('it works', async () => /working/.test((await row('My talk'))?.hint ?? ''))
  assert.match((await row('Old talk')).hint, /not finished.*resume/i, 'a session the power cut stopped')
  await w.click('CANCEL')
  await idle()
  assert.ok(fs.existsSync(old))
  await openRow('Old talk')
  await until('Old talk works', async () => /working/.test((await row('Old talk')).hint))
  assert.match((await row('My talk')).hint, /not finished.*resume/i)
  assert.equal((await rows()).filter((r) => /working/.test(r.hint)).length, 1)
  // the app dies with the run on, the person opens it again and starts another video
  w.app.kill('SIGKILL')
  await w.gone
  w.sweep()
  w.exited = null
  await w.open()
  assert.equal((await rows()).filter((r) => /working/.test(r.hint)).length, 0)
  await openRow('My talk')
  await until('My talk works', async () => /working/.test((await row('My talk')).hint))
  assert.match((await row('Old talk')).hint, /not finished.*resume/i)
})

for (const [kind, name, start] of [
  ['render-clip', 'a clip edit', () => w.call('run_edit_render', { jobId: ID(1), clip: 1 })],
  ['bootstrap', 'a starter pack download', () => w.call('run_audio_bootstrap')]
]) {
  test(`while a run works CANCEL stays, also when ${name} beside it ends`, async () => {
    const clip = { start: 0, end: 9, score: 80, best_platform: 'reels', platform_scores: {}, subscores: {}, adjustments: [], signals_fired: [],
      signals_missing: [], confidence: 'high', summary: 'A finished clip', arousal_pct: 50, heatmap_pct: null, curve_score: 1, music: null }
    const done = (stage, data) => JSON.stringify({ stage, schema_version: 1, created_at: 0, data })
    w.session(ID(1), {
      'ingest.json': ingest('Other talk', '/o.mp4'), 'clips/clip_00.mp4': 'x',
      'score.json': done('score', { clips: [clip], llm_mode: 'publik', model: 'm', scored_count: 1 }),
      'render.json': done('render', { emoji_ok: true, caption_preset: 'classic', outputs: [{ clip: 0, path: path.join(w.jobs, ID(1), 'clips/clip_00.mp4'), score: 80, best_platform: 'reels', duration: 9, words: 9, event_tags: 0 }] })
    }, { source: '/o.mp4' })
    w.scenario({ run: { finish_steps: ['ingest'], then: 'asr', tree: {} }, [kind]: { seconds: 5 } })
    await openPageAgain()
    // the person starts it in the clips of a finished session, goes back, and cuts the next video
    await openRow('Other talk')
    await until('its clips show', () => w.has(/back/i))
    await start()
    await w.click(/back/i)
    await until('the studio shows', () => w.page(() => !!document.querySelector('.ed-source-row')))
    await cutIt()
    await until('the run works', () => row('My talk'))
    assert.equal(await w.has('CANCEL'), 1)
    assert.ok(!(await w.events()).some((e) => e.event === 'result'), 'both work now')
    await until(name + ' ends', async () => (await w.events()).some((e) => e.event === 'result'))
    await sleep(500)
    assert.equal(w.alive().filter((p) => p.kind === 'run').length, 1, 'the run works on')
    const then = await w.text()
    if (await w.has(/back/i)) await w.click(/back/i)
    await until('the studio shows', () => w.page(() => !!document.querySelector('.ed-source-row')))
    assert.equal(await w.has('CANCEL'), 1, 'no CANCEL for a run that works. The page after the end of the other work: ' + then.slice(0, 300))
    await w.click('CANCEL')
    await idle()
    assert.deepEqual(w.alive(), [])
  })
}

test('DEL-5: only Delete after a question that names the session deletes', async () => {
  const d = dice(1005)
  const names = ['My talk', 'Q&A "live" <b>bold</b>', '日本語のポッドキャスト 🎙', 'שיחה ארוכה', 'x'.repeat(180), "it's 100% / done\\", 'a', 'My talk 2']
  const left = new Set()
  names.forEach((t, i) => { w.session(ID(i), { 'ingest.json': ingest(t, '/v' + i), 'clips/clip_01.mp4': 'clip' }); left.add(i) })
  w.session(ID(40)) // stopped before its video was read: no title yet
  names[40] = ID(40)
  left.add(40)
  const running = 'Running one'
  w.scenario({ resume: { tree: {}, then: 'asr', seconds: 300 } })
  w.session(ID(41), { 'ingest.json': ingest(running, '/r') })
  await openPageAgain()
  await openRow(running)
  await until('it works', () => w.alive().length === 1)
  for (let i = 0; i < 40 && left.size; i++) {
    const n = d.pick([...left])
    const answer = d.pick(['Keep', 'Keep', 'closed', 'Delete'])
    const before = w.snapshot(w.home, [...w.noise, path.join(w.jobs, ID(41))])
    await answerWith(answer)
    await w.forget()
    await pressX(names[n])
    const [q, more] = await until('a question', async () => { const a = await asked(); return a.length && a })
    assert.equal(more, undefined, 'one question')
    const words = q.title + ' ' + q.message
    assert.ok(words.includes(names[n]), 'the question names the session: ' + words)
    assert.match(words, /finished clips/i)
    assert.match(words, /original video.*stay|stay.*original video/i)
    assert.match(words, /Downloads.*stay|stay.*Downloads/i)
    assert.deepEqual(Object.values(q.buttons).flat().sort(), ['Delete', 'Keep'])
    if (answer === 'Delete') {
      await until('the row is gone', async () => !(await row(names[n])))
      left.delete(n)
      assert.ok(!fs.existsSync(path.join(w.jobs, ID(n))))
    } else {
      await sleep(150)
      assert.deepEqual(w.snapshot(w.home, [...w.noise, path.join(w.jobs, ID(41))]), before)
      assert.ok(await row(names[n]))
    }
    const sent = (await w.calls('delete_job')).map((c) => c.args.jobId)
    assert.deepEqual(sent, answer === 'Delete' ? [ID(n)] : [])
    assert.equal(w.alive().length, 1, 'the run beside it goes on')
    assert.equal(await w.has('CANCEL'), 1)
  }
})
/** The rail reads the folders at start; a reload is what a person gets from closing and opening. */
async function openPageAgain(shows = '.ed-studio') {
  const before = w.seen.main
  w.page(() => { setTimeout(() => location.reload(), 0) }).catch(() => {})
  await until('the page is new', () => w.seen.main > before, 30_000)
  await until('the page shows', () => w.page((shows) => !!document.querySelector(shows), shows).catch(() => false), 30_000)
  await sleep(200)
}

test('Delete on the working session stops it first, takes the folder and the row, and nothing else', async () => {
  fs.writeFileSync(MOVIE(), 'the source')
  fs.writeFileSync(w.dir + '/home/Downloads/clip.mp4', 'saved')
  fs.mkdirSync(w.home + '/models')
  fs.writeFileSync(w.home + '/models/m.bin', 'model')
  w.session(ID(1), { 'ingest.json': ingest('Other talk', '/o.mp4'), 'clips/clip_01.mp4': 'clip' }, { source: '/o.mp4' })
  w.scenario({ run: { finish_steps: ['ingest'], then: 'render', tree: { ignore_term: true, breeds: true, children: [{}, { orphan: true }] } } })
  const before = w.snapshot(w.dir, w.noise)
  await cutIt()
  await until('the row is there', () => row('My talk'))
  assert.ok((await rows()).every((r) => r.x === 1), 'an x at every session, also in a run')
  await sleep(500)
  await answerWith('Keep')
  await pressX('My talk')
  await until('asked', async () => (await asked()).length)
  await sleep(300)
  assert.ok(w.alive().length > 2, 'Keep: the run goes on')
  assert.equal(await w.has('CANCEL'), 1)
  await answerWith('Delete')
  await pressX('My talk')
  await until('the row is gone', async () => !(await row('My talk')), 20_000)
  assert.deepEqual(w.alive(), [])
  await idle()
  await sleep(400)
  assert.deepEqual(w.snapshot(w.dir, w.noise), before)
  assert.doesNotMatch(await w.text(), /unexpected|stopped at/i)
  // and the same video starts from nothing
  w.scenario({ run: { finish_steps: ['ingest'], then: 'asr', tree: {} } })
  await cutIt()
  await until('a new session', () => w.starts('run').length === 2)
})

/** Quit as the Dock and Cmd-Q do it: the system asks the app to end. */
const quit = () => execFileSync('osascript', ['-l', 'JavaScript', '-e',
  `ObjC.import('AppKit'); $.NSRunningApplication.runningApplicationWithProcessIdentifier(${w.app.pid}).terminate`])
const askToQuit = () => w.page(() => window.__realInvoke('plugin:event|emit', { event: 'confirm-quit', payload: null }))
const askedToQuit = async () => /Quit anyway/i.test(await w.text())

const allAtWork = async () => {
  w.session(ID(1), {}, { source: '/other.mp4' })
  w.scenario({
    run: { finish_steps: ['ingest'], then: 'asr', tree: { ignore_term: true, children: [{ orphan: true }, { children: [{}, {}] }] } },
    'render-clip': { tree: { children: [{}] } }, bootstrap: { tree: { children: [{}] } }
  })
  await cutIt()
  await w.call('run_edit_render', { jobId: ID(1), clip: 1 })
  await w.call('run_audio_bootstrap')
  await until('all work', () => w.alive().length >= 9)
}

test('the question about quitting: "Keep working" keeps all, "Quit and stop" ends the app and everything it started', async () => {
  await allAtWork()
  // the app asks its page this way when the window's close button is pressed
  await askToQuit()
  await until('the page asks', askedToQuit, 5000)
  assert.ok(w.alive().length >= 9, 'nothing stops before the answer')
  await w.click(/Keep working/)
  await sleep(300)
  assert.ok(w.alive().length >= 9)
  await askToQuit()
  await until('the page asks again', askedToQuit, 5000)
  w.page(() => window.__button(/Quit and stop/i)[0].click()).catch(() => {})
  await Promise.race([w.gone, sleep(20_000)])
  assert.ok(w.exited, 'the app ended')
  await sleep(300)
  assert.deepEqual(w.alive(), [], 'left behind by Quit')
})

test('Quit from the Dock or the menu in a run: nothing of the run is left when the app is gone', async () => {
  await allAtWork()
  quit()
  // either the app asks first, or it goes; both are fine as long as it takes the run with it
  await until('it asks or it goes', async () => w.exited || await askedToQuit(), 8000)
  if (!w.exited) w.page(() => window.__button(/Quit and stop/i)[0].click()).catch(() => {})
  await Promise.race([w.gone, sleep(20_000)])
  assert.ok(w.exited, 'the app ended')
  await sleep(1000)
  assert.deepEqual(w.alive().filter((p) => p.kind === 'run'), [], 'the run goes on with no app')
  assert.deepEqual(w.alive(), [], 'other work goes on with no app')
})

test('Quit with nothing at work ends the app at once', async () => {
  quit()
  await Promise.race([w.gone, sleep(8000)])
  assert.ok(w.exited, 'the app ended')
})

const opened = async () => (await w.calls()).filter((c) => /opener/.test(c.cmd)).map((c) => c.args.url)
const noBrowser = () => w.page(() => { window.__answers['plugin:opener|open_url'] = async () => null })

test('brain & keys: a signed-in person needs no key, and each key has a button to its page', async () => {
  await noBrowser()
  await w.click(/API keys/)
  const text = await until('the keys show', async () => { const t = await w.text(); return /gemini/i.test(t) && /jamendo/i.test(t) && t })
  assert.match(text, /signed in[\s\S]{0,200}(no|nothing|not)[\s\S]{0,60}(key|token)/i)
  const n = await w.has(/GET A FREE KEY/)
  assert.equal(n, 4)
  await w.page(() => window.__button(/GET A FREE KEY/i).forEach((b) => b.click()))
  const hosts = (await opened()).map((u) => new URL(u)).map((u) => (assert.equal(u.protocol, 'https:'), u.hostname))
  assert.deepEqual(hosts.sort(), ['aistudio.google.com', 'devportal.jamendo.com', 'freesound.org', 'www.pexels.com'])
})

test('set-up: a signed-in person needs no key, and the Gemini key has a button to its page', async () => {
  fs.rmSync(path.join(w.home, 'onboarded'))
  await openPageAgain('button')
  await noBrowser()
  // go through the screens as a person who reads each one
  let all = ''
  for (let i = 0; i < 8 && !(await w.page(() => !!document.querySelector('.ed-studio'))); i++) {
    all += await w.text()
    await w.page(() => window.__button(/use my own ai|own gemini key|add key|get a free key|key|gemini/i).forEach((b) => b.click()))
    await sleep(150)
    all += await w.text()
    if ((await opened()).length) break
    await w.page(() => window.__button(/set it up|next|continue|start|go on|begin/i)[0]?.click())
    await sleep(150)
  }
  assert.match(all, /(no|nothing|not)[\s\S]{0,60}(key|token)/i)
  assert.ok((await opened()).some((u) => new URL(u).hostname === 'aistudio.google.com'), 'the button opens the Gemini key page: ' + all.slice(-900))
})
