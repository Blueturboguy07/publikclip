// A person who restyles a finished session, at the real page of the real app: STYLE-2 (the way
// back is always open) and FILE-2 of docs/INVARIANTS.md. What the pipeline does to the files is in
// pipeline/tests/test_restyle_cancel.py; here the pipeline is a stand-in that only works or waits.
import { test, beforeEach, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import path from 'node:path'
import { World, until, ingest } from './world.mjs'

let w
const ID = '20261201-101001-abc001'
const CAMERA = { pan_duration_s: 0.6, deadzone_frac: 0.05, punch_in: true, punch_in_sensitivity: 1, zoom_lock_per_scene: true }
const done = (stage, data) => JSON.stringify({ stage, schema_version: 1, created_at: 0, data })
const clip = (n) => ({
  start: n * 20, end: n * 20 + 9, score: 80 - n, best_platform: 'reels', platform_scores: {}, subscores: {}, adjustments: [], signals_fired: [],
  signals_missing: [], confidence: 'high', summary: 'Clip ' + n, arousal_pct: 50, heatmap_pct: null, curve_score: 1, music: null
})

/** A finished session with this style, as DIRECT and RENDER leave it. */
function finished(captions, camera) {
  const camera_settings = { speaker_change: camera, ...CAMERA }
  const file = (n) => path.join(w.jobs, ID, `clips/clip_0${n}.mp4`)
  w.session(ID, {
    'ingest.json': ingest('My talk', '/talk.mp4'), 'clips/clip_00.mp4': 'a', 'clips/clip_01.mp4': 'b',
    'score.json': done('score', { clips: [clip(0), clip(1)], llm_mode: 'publik', model: 'm', scored_count: 2 }),
    'camera.json': done('camera', { trajectories: {}, stats: [], camera_settings }),
    'render.json': done('render', {
      emoji_ok: true, captions_burned: true, caption_preset: captions, camera_settings,
      outputs: [0, 1].map((n) => ({ clip: n, path: file(n), score: 80 - n, best_platform: 'reels', duration: 9, words: 9, event_tags: 0 }))
    })
  }, { source: '/talk.mp4' })
}
beforeEach(async () => { w = await World.start() }, { timeout: 120_000 })
afterEach(async () => { await w?.stop(); w = null })

async function openSession() {
  const before = w.seen.main
  w.page(() => { setTimeout(() => location.reload(), 0) }).catch(() => {})
  await until('the page is new', () => w.seen.main > before, 30_000)
  await until('the session is in the list', () => w.page(() => !!document.querySelector('.ed-job-row')).catch(() => false), 30_000)
  await w.page(() => document.querySelector('.ed-job-row').click())
  await until('the clip view opens', () => w.has(/^Score\b/i))
  await w.click(/^Score\b/i)
  await until('its clips show', () => w.has(/RESTYLE ALL/))
}
/** The chosen style of the restyle controls, as the person sees them. */
const chosen = () => w.page(() => [
  document.querySelector('select[aria-label="Restyle caption preset"]')?.value.toLowerCase(),
  document.querySelector('select[aria-label="Restyle camera mode"]')?.value.toLowerCase()
])
const pickRestyle = (label, value) => w.page((label, value) => {
  const s = document.querySelector(`select[aria-label="${label}"]`)
  Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(s, value)
  s.dispatchEvent(new Event('change', { bubbles: true }))
}, label, value)
const ready = () => w.page(() => !window.__button(/RESTYLE ALL/i)[0].disabled)
const asked = () => w.starts('resume').at(-1).args.join(' ')

test('STYLE-2: a session with a pan camera can go back to hard cuts', async () => {
  finished('classic', 'pan')
  await openSession()
  await pickRestyle('Restyle camera mode', 'cut')
  assert.ok(await ready(), 'RESTYLE is off: the page takes "cut" for what the clips have now')
  w.scenario({ resume: { then: 'camera', tree: {} } })
  await w.click(/RESTYLE ALL/)
  await until('it works', () => w.starts('resume').length === 1)
  assert.match(asked(), /--captions classic/)
  assert.match(asked(), /--camera cut/)
})

for (const camera of ['cut', 'pan', 'locked']) {
  test(`STYLE-2: the page shows the style the clips have (beast, ${camera})`, async () => {
    finished('beast', camera)
    await openSession()
    assert.deepEqual(await chosen(), ['beast', camera])
    assert.equal(await ready(), false, 'nothing is changed yet')
  })
}

test('STYLE-2: new captions for a session with a pan camera keep the pan', async () => {
  finished('classic', 'pan')
  await openSession()
  w.scenario({ resume: { then: 'render', tree: {} } })
  await pickRestyle('Restyle caption preset', 'beast')
  await w.click(/RESTYLE ALL/)
  await until('it works', () => w.starts('resume').length === 1)
  assert.match(asked(), /--captions beast/)
  assert.doesNotMatch(asked(), /--camera (cut|locked)/, 'the person did not touch the camera')
})

test('FILE-2 STYLE-2: after CANCEL of a restyle the session opens with all its clips, and the next restyle starts', async () => {
  finished('classic', 'cut')
  await openSession()
  w.scenario({ resume: { then: 'render', tree: { children: [{}] } } })
  await pickRestyle('Restyle caption preset', 'beast')
  await w.click(/RESTYLE ALL/)
  await until('it works', async () => w.alive().length === 2 && (await w.has('CANCEL')))
  await w.click('CANCEL')
  await until('the page is idle', async () => (await w.has(/CHOOSE FILE/)) && !(await w.has(/CANCEL/)))
  assert.deepEqual(w.alive(), [])
  await w.page(() => document.querySelector('.ed-job-row').click())
  await until('the clip view opens', () => w.has(/^Score\b/i))
  await w.click(/^Score\b/i)
  await until('its clips show', () => w.has(/RESTYLE ALL 2 CLIPS/))
  assert.deepEqual(await chosen(), ['classic', 'cut'], 'the style the clips have, not the one that was cancelled')
  await pickRestyle('Restyle caption preset', 'beast')
  await w.click(/RESTYLE ALL/)
  await until('it works again', () => w.starts('resume').length === 2)
  assert.match(asked(), /--captions beast/)
})
