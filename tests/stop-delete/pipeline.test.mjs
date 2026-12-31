// The real app with the real pipeline and the real ffmpeg, on a phone-like video whose frame rate
// changes. The network is dead (a proxy that takes the call and never answers), so TRANSCRIBE
// waits for its model and every step before it is real.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import net from 'node:net'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { World, sleep, until } from './world.mjs'

const here = fileURLToPath(new URL('.', import.meta.url))
const pipeline = path.resolve(here, '../../pipeline')
const python = process.env.STOPTEST_PYTHON ?? pipeline + '/.venv/bin/python'
const ffmpeg = process.env.PUBLIKCLIP_FFMPEG
const skip = !ffmpeg || !fs.existsSync(python) ? 'set PUBLIKCLIP_FFMPEG and run `uv sync --group dev --group pipeline` first' : false

let w, silent, movie
before(async () => {
  if (skip) return
  silent = net.createServer(() => {}).listen(0, '127.0.0.1')
  await new Promise((r) => silent.once('listening', r))
  const dead = `http://127.0.0.1:${silent.address().port}`
  w = await World.start({
    uv: here + 'real_uv.sh',
    env: { STOPTEST_PYTHON: python, STOPTEST_PIPELINE: pipeline, PUBLIKCLIP_FFMPEG: ffmpeg, HTTPS_PROXY: dead, HTTP_PROXY: dead, NO_PROXY: '127.0.0.1,localhost' }
  })
  movie = w.dir + '/home/Movies/holiday talk.mp4'
  execFileSync(ffmpeg, ['-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=size=1920x1080:rate=30:duration=90', '-f', 'lavfi', '-i', 'sine=frequency=300:duration=90',
    '-vf', "select='if(lt(mod(t,10),5),1,not(mod(n,3)))'", '-fps_mode', 'vfr', '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'aac', movie])
}, { timeout: 120_000 })
after(async () => { silent?.close(); await w?.stop() })

const heard = async (stage, message = /./) => (await w.events()).some((e) => e.stage === stage && message.test(e.message ?? ''))
const tool = (name) => w.alive().filter((p) => new RegExp(`(^|/)${name} `).test(p.command))
const cutIt = async () => {
  await w.source(movie)
  await until('CUT IT can be pressed', () => w.page(() => window.__button(/Make clips/i)[0]?.disabled === false))
  await w.click(/Make clips/)
}
const cancel = async () => {
  await w.click('CANCEL')
  await until('the page is idle', async () => (await w.has(/CHOOSE FILE/)) && !(await w.has(/CANCEL/)))
  assert.deepEqual(w.alive(), [])
  assert.doesNotMatch(await w.text(), /unexpected|stopped at/i)
}
const probe = (file) => execFileSync(ffmpeg, ['-v', 'error', '-xerror', '-i', file, '-f', 'null', '-'], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] })

test('install, INGEST and TRANSCRIBE: each cancel ends every real process, and each go-on uses what is finished', { skip, timeout: 300_000 }, async () => {
  // 1. the first-run install
  fs.writeFileSync(w.dir + '/slow-sync', '')
  await cutIt()
  await until('the install works', () => w.alive().some((p) => p.command.includes('/downloading')), 60_000)
  await cancel()
  fs.rmSync(w.dir + '/slow-sync')
  const sessions = () => fs.readdirSync(w.jobs)

  // 2. the same video again; cancel while ffmpeg writes the steady-rate copy
  await cutIt()
  await until('ffmpeg works', () => tool('ffmpeg').some((p) => /media_cfr|\.mp4/.test(p.command)) && heard('ingest'), 90_000)
  await sleep(700)
  await cancel()
  assert.equal(sessions().length, 1, 'one video, one session')
  const dir = path.join(w.jobs, sessions()[0])
  assert.equal(fs.existsSync(dir + '/media_cfr.mp4'), false, 'a half-written copy looks finished')

  // 3. go on from the rail, to TRANSCRIBE
  await w.forget()
  await w.page(() => document.querySelector('.ed-job-row').click())
  await until('TRANSCRIBE works', () => heard('asr'), 180_000)
  for (const f of ['media_cfr.mp4', 'audio16k.wav']) probe(path.join(dir, f))
  const when = () => ['ingest.json', 'media_cfr.mp4', 'audio16k.wav'].map((f) => fs.statSync(path.join(dir, f)).mtimeMs)
  const first = when()
  await sleep(1500)
  await cancel()

  // 4. CUT IT on the same video: INGEST is not done again
  await w.forget()
  await cutIt()
  await until('TRANSCRIBE works again', () => heard('asr'), 60_000)
  assert.deepEqual(when(), first)
  assert.equal(sessions().length, 1)
  await cancel()

  // 5. Delete takes the session and leaves the video
  await w.page(() => {
    window.__answers['plugin:dialog|message'] = async () => 'Delete'
    document.querySelector('button[aria-label^=Delete]').click()
  })
  await until('no session', () => sessions().length === 0)
  probe(movie)
})
