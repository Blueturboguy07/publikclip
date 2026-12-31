// OP24, OP25 and OP26 as written in docs/INVARIANTS.md. Expected values are worked out from the rule text.
import * as fc from 'fast-check'
import { describe, expect, it } from 'vitest'
import { fmtGuess, fmtRate, isSettled, type PostState } from '../src/desk/model'
import { problemsOf } from '../src/desk/problems'
import { row } from './make'

const mixed = (s: string) => fc.array(fc.boolean(), { minLength: s.length, maxLength: s.length }).map(up => [...s].map((c, i) => (up[i] ? c.toUpperCase() : c)).join(''))
const filler = fc.stringMatching(/^[qzxj]{0,6}$/)
// no line has white space at its ends: the app cuts it off, and on a page nobody can see it
const holding = (...words: string[]) => fc.tuple(filler, fc.constantFrom(...words).chain(mixed), filler).map(([a, w, b]) => `QQ ${a} ${w} ${b}`.trim())
const pulled = (...words: string[]) => fc.tuple(mixed('pull failed: '), holding(...words)).map(([p, t]) => p + t)

type Want = { title: string; act: string } | null
const shaped = (line: fc.Arbitrary<string>, title: string, act: string) => line.map(l => ({ line: l.trim(), want: { title, act } as Want }))
const other = (line: fc.Arbitrary<string>) => line.map(l => ({ line: l.trim(), want: null as Want }))

const stop = fc.oneof(
  shaped(holding('no space left on device', 'not enough space on the disk', 'database or disk is full'), 'The disk of the PC is full', 'Free up space on the PC'),
  shaped(holding('database disk image is malformed', 'file is not a database'), "The bot's database is damaged", 'Ask for a repair'),
  shaped(pulled('authentication failed', 'could not read username', 'could not read password', 'permission denied (publickey', 'invalid username or password', 'invalid username or token'), 'The bot is signed out of GitHub', 'Sign in to GitHub on the PC'),
  shaped(pulled('not possible to fast-forward', 'diverg', 'would be overwritten', 'unmerged', 'unresolved conflict', 'not concluded your merge'), 'The bot cannot install its updates', 'Ask for a repair'),
  shaped(filler.map(f => `commands.json: ${f}`), 'The bot cannot read its list of commands', 'Ask for a repair'),
  shaped(fc.constantFrom('JSONDecodeError', 'UnicodeDecodeError', 'ValueError').map(k => `commands.json unreadable: ${k}: zq`), 'The bot cannot read its list of commands', 'Ask for a repair')
)
/** the words of a shape without what the shape also asks for */
const near = fc.oneof(
  other(holding('authentication failed', 'would be overwritten', 'diverg', 'could not read password')),
  other(pulled('invalid username or', 'zq network is slow')),
  other(filler.map(f => `QQ commands.json: ${f}`)),
  other(fc.constantFrom('commands.json unreadable: PermissionError: zq', 'commands.json unreadable: OSError: zq')),
  other(holding('no space', 'database is locked', 'disk'))
)
const unknown = other(filler.map(f => `QQ ${f} zq`))
const line = fc.oneof(stop, near, unknown)
const skipped = fc.constantFrom<unknown>('', '   ', '\n\t', null, 5, {}, ['zq'], 'unreadable data: metrics: 2 rows', 'unreadable data: no space left on device')

describe('OP24', () => {
  it('OP24 each line with text is drawn exactly once, in the order sent, in one of the two lists; a line is a stop only by its shape', () => {
    fc.assert(fc.property(fc.array(fc.oneof({ weight: 5, arbitrary: line }, { weight: 1, arbitrary: skipped.map(v => ({ line: v, want: undefined })) }), { maxLength: 10 }), fc.boolean(), (made, twice) => {
      const list = twice ? [...made, ...made] : made
      const got = problemsOf(JSON.parse(JSON.stringify(list.map(x => x.line))))
      const kept = list.filter(x => x.want !== undefined) as { line: string; want: Want }[]
      const stops = kept.filter(x => x.want)
      const rest = kept.filter(x => !x.want)
      expect(got.act.map(n => n.raw)).toEqual(stops.map(x => x.line))
      expect(got.act.map(n => n.title)).toEqual(stops.map(x => x.want!.title))
      // the exact words of the act have a test of their own below
      got.act.forEach((n, i) => expect(n.act!.endsWith(stops[i].want!.act)).toBe(true))
      expect(got.know.map(n => n.raw)).toEqual(rest.map(x => x.line))
      for (const n of got.know) {
        expect(n.act).toBeNull()
        expect(n.title.trim()).not.toBe('')
      }
      const ids = [...got.act, ...got.know].map(n => n.id)
      expect(new Set(ids).size).toBe(ids.length)
    }), { numRuns: 1500 })
  })
  it('OP24 the act of each shape is exactly as written', () => {
    for (const [l, act] of [
      ['no space left on device', 'Free up space on the PC'], ['file is not a database', 'Ask for a repair'], ['pull failed: authentication failed', 'Sign in to GitHub on the PC'],
      ['pull failed: diverged', 'Ask for a repair'], ['commands.json: zq', 'Ask for a repair']
    ]) expect(problemsOf([l]).act.map(n => n.act)).toEqual([act])
  })
  it('OP24 a line of no known shape reads exactly "The bot reported a problem."', () => {
    fc.assert(fc.property(filler, f => {
      expect(problemsOf([`QQ ${f} zq`]).know.map(n => n.title)).toEqual(['The bot reported a problem.'])
    }))
  })
  it('OP24 the fifth shape is the only one where case counts', () => {
    for (const l of ['Commands.json: zq', 'COMMANDS.JSON: zq', 'commands.json unreadable: jsondecodeerror: zq']) {
      expect(problemsOf([l]).act).toEqual([])
      expect(problemsOf([l]).know).toHaveLength(1)
    }
  })
  it('OP24 the first matching shape wins', () => {
    expect(problemsOf(['pull failed: authentication failed: no space left on device']).act.map(n => n.title)).toEqual(['The disk of the PC is full'])
    expect(problemsOf(['pull failed: would be overwritten: authentication failed']).act.map(n => n.title)).toEqual(['The bot is signed out of GitHub'])
  })
  it('OP24 anything that is no list gives nothing', () => {
    for (const v of [undefined, null, 'zq', 7, {}, true]) expect(problemsOf(v)).toEqual({ act: [], know: [] })
  })
})

describe('OP25', () => {
  const amount = fc.constantFrom<number | null>(null, 0, 0.001, 0.01, 7.25)
  const states: PostState[] = ['pending', 'approved', 'paid', 'rejected', 'unknown', 'failed', 'unconfirmed', 'lost']
  it('OP25 settled if and only if approved or paid, or an approved or a paid amount above 0', () => {
    fc.assert(fc.property(fc.constantFrom(...states), amount, amount, (state, net, paid) => {
      expect(isSettled(row({ state, net, paid }))).toBe(state === 'approved' || state === 'paid' || (net !== null && net > 0) || (paid !== null && paid > 0))
    }), { numRuns: 1000 })
  })
  it('OP25 words of an estimate: Unknown, "under $0.01" below half a cent, else "~" and two decimals', () => {
    expect(fmtGuess(null)).toBe('Unknown')
    expect(fmtGuess(0)).toBe('~$0.00')
    // ten-thousandths of a dollar, ties of rounding left out
    fc.assert(fc.property(fc.integer({ min: 1, max: 9_999_999 }).filter(n => n % 100 !== 50), n => {
      const cents = Math.floor((n + 50) / 100)
      const want = n < 50 ? 'under $0.01' : `~$${Math.floor(cents / 100)}.${String(cents % 100).padStart(2, '0')}`
      expect(fmtGuess(n / 10_000).replace(/,/g, '')).toBe(want)
    }), { numRuns: 2000 })
  })
})

describe('OP26', () => {
  it('OP26 a rate keeps all its decimals, at least two, and no needless zeros behind the second', () => {
    for (const [r, words] of [[0.405, '$0.405'], [0.4, '$0.40'], [2, '$2.00'], [0.41, '$0.41'], [0.000001, '$0.000001']] as const) expect(fmtRate(r)).toBe(words)
    expect(fmtRate(null)).toBe('Unknown')
    fc.assert(fc.property(fc.oneof(fc.integer({ min: 0, max: 999_999_999 }), fc.integer({ min: 0, max: 999_999 }).map(n => n * 1000)), m => {
      const decimals = String(m % 1e6).padStart(6, '0').replace(/0+$/, '').padEnd(2, '0')
      expect(fmtRate(m / 1e6).replace(/,/g, '')).toBe(`$${Math.floor(m / 1e6)}.${decimals}`)
    }), { numRuns: 2000 })
  })
})
