// node --test app/tests/runhelp.test.ts (Node 22.18+ runs TypeScript as is)
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  errorLine, explainStop, liveStage, runMinutes, runTimeLine, videoCostLine, videoCostMicros, splitStage,
  runNeedsMicros, runNeedsLine, holdLine
} from '../src/runhelp.ts'

// The exact error texts the blind testers saw (runs/r2 and r2b reports).
const WIN_SPEAKERS =
  'diarize: ImportError: Lazy import of LazyModule(package=None, target=speechbrain.integrations.k2_fsa, loaded=False) failed'
const MAC_403 = 'asr: Could not load the small speech model: HTTP Error 403: rate limit exceeded'
const JUDGE_402 =
  'score: publik API: Your publik balance is too low for this request. Add credit. https://publikhq.com/wallet — or switch to your own Gemini key in Settings.'

test('the stage comes from the error prefix', () => {
  assert.deepEqual(splitStage(WIN_SPEAKERS)[0], 'diarize')
  assert.deepEqual(splitStage('no prefix here'), [null, 'no prefix here'])
})

test('the Windows SPEAKERS error gets a step name, advice and the details', () => {
  const s = explainStop(WIN_SPEAKERS)
  assert.equal(s.stage, 'diarize')
  assert.equal(s.kind, 'other')
  assert.match(s.title, /stopped at SPEAKERS/)
  assert.match(s.advice, /Try again starts at SPEAKERS/)
  assert.doesNotMatch(s.title + s.advice, /LazyModule|ImportError/)
  assert.equal(s.detail, WIN_SPEAKERS)
})

test('a 403 rate limit says wait, then Try again', () => {
  const s = explainStop(MAC_403)
  assert.equal(s.kind, 'busy')
  assert.match(s.advice, /Wait 5 to 10 minutes/)
})

test('a 402 at JUDGE says the balance is used up', () => {
  const s = explainStop(JUDGE_402)
  assert.equal(s.kind, 'credit')
  assert.match(s.title, /stopped at JUDGE: your publik balance is used up/)
})

test('other plain causes', () => {
  assert.equal(explainStop('events: [Errno 28] No space left on device').kind, 'disk')
  assert.equal(explainStop('ingest: File not found: /x.mp4').kind, 'file')
  assert.equal(explainStop('events: Model download failed for panns: HTTP 503').kind, 'network')
  assert.equal(explainStop('asr: MemoryError').kind, 'memory')
  // the sidecar died with no result: the stage comes from the progress rows
  assert.equal(explainStop('The work stopped unexpectedly.', 'render').stage, 'render')
})

test('the live stage is the last one that started and did not finish', () => {
  assert.equal(liveStage({ ingest: { fraction: 1 }, asr: { fraction: 1 }, diarize: { fraction: 0.2 } }), 'diarize')
  assert.equal(liveStage({ ingest: { fraction: 1 } }), null)
})

test('the time range covers the measured runs (6 minutes: 22 to 31 minutes)', () => {
  const [lo, hi] = runMinutes(345)
  assert.ok(lo <= 22 && hi >= 31, `${lo}-${hi}`)
  assert.match(runTimeLine(345), /^About 15 to 35 minutes for this 6-minute video/)
  assert.match(runTimeLine(3600), /h/)
})

test('the cost of one video uses the price in force, and doubles on 2027-01-01', () => {
  const dec = Date.parse('2026-12-12T12:00:00Z')
  const jan = Date.parse('2027-01-02T12:00:00Z')
  // publik usage rows for the test account: $0.126 to $0.161 for a 6-minute
  // video; the Windows cloud run on Dec 12 recorded $0.127 (27 calls).
  assert.deepEqual(videoCostMicros(dec), [126_000, 161_000])
  assert.equal(videoCostMicros(jan)[1], 161_000 * 2)
  assert.equal(videoCostLine(dec), 'about $0.13 to $0.17')
  assert.equal(videoCostLine(jan), 'about $0.25 to $0.33')
})

test('the balance check asks for the whole job plus one vision hold, not one call', () => {
  const dec = Date.parse('2026-12-12T12:00:00Z')
  // the whole job's high end ($0.161) + one vision call's hold ($0.051)
  assert.equal(runNeedsMicros(dec), 212_000)
  assert.equal(runNeedsLine(dec), '$0.22')
  assert.equal(holdLine(dec), '$0.05')
  // $0.17 covers the job's cost but not the last call's hold: the panel shows
  assert.ok(170_000 < runNeedsMicros(dec))
})

test('a refused model download (HTTP 403) is not called a rate limit', () => {
  const s = explainStop(
    "listen: Couldn't prepare the audio-event model: Model download failed for panns-cnn14-decisionlevelmax: HTTP 403"
  )
  assert.equal(s.kind, 'network')
  assert.match(s.title, /refused the download \(HTTP 403\)/)
  assert.doesNotMatch(s.title + s.advice, /too many requests|Wait 5 to 10/)
})

test('an error line for a bug report holds the type of the error, never the name of the video', () => {
  assert.equal(errorLine(explainStop(WIN_SPEAKERS).title, WIN_SPEAKERS),
    'The run stopped at SPEAKERS because of an error in publikclip. (ImportError)')
  assert.equal(errorLine(explainStop(MAC_403).title, MAC_403),
    'The run stopped at TRANSCRIBE: a server refused the request for now (too many requests). (HTTP Error 403)')
  const raw = "ingest: file not found: /Users/anna/Movies/Anna's wedding.mp4"
  assert.equal(errorLine(explainStop(raw).title, raw), 'The run stopped at INGEST: the video file is not where it was.')
})
