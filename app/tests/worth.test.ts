import { describe, expect, it } from 'vitest'
import { campaignRows, nextUp } from '../src/desk/campaigns'
import type { RawCampaign, RawStatus } from '../src/desk/types'

const NOW = Date.parse('2026-12-27T20:00:00Z')
const profit = (rank: number, state = 'test', more = {}) => ({ rank, state, usd_per_clip: 2.5, p_paid: 0.124, reason: `Reason ${rank}.`, ...more })
const camp = (id: string, p: RawCampaign['profit'], more: RawCampaign = {}): RawCampaign => ({ id, title: id, source: 'contentrewards', status: 'joined', profit: p, ...more })
const rowsOf = (list: RawCampaign[]) => campaignRows({ campaigns: list } as RawStatus, [], NOW)
const worth = (p: unknown) => rowsOf([camp('a', p as RawCampaign['profit'])])[0].worth

describe('CA15 worth of the next clip', () => {
  it('reads a whole answer', () => {
    expect(worth(profit(1))).toEqual({ rank: 1, state: 'test', usd: 2.5, paid: 12, reason: 'Reason 1.' })
  })
  it('drops an answer with a part missing or odd', () => {
    for (const p of [null, undefined, {}, profit(1, 'maybe'), profit(1, 'keep', { reason: '' }), profit(1, 'keep', { usd_per_clip: null }), profit(1, 'keep', { rank: null })])
      expect(worth(p)).toBeNull()
  })
  it('leaves out a chance that is no chance, and keeps 0 and 1', () => {
    expect([-0.1, 1.2, null, 0, 1].map((v) => worth(profit(1, 'keep', { p_paid: v }))?.paid)).toEqual([null, null, null, 0, 100])
  })
  it('lists the first three by rank, only keep or test, only joined and not skipped', () => {
    const rows = rowsOf([
      camp('five', profit(5)),
      camp('dropped', profit(1, 'drop')),
      camp('waits', profit(2, 'wait')),
      camp('open', profit(3), { status: 'open' }),
      camp('blocked', profit(4), { blocked: 'required_overlay' }),
      camp('kept', profit(8, 'keep')),
      camp('six', profit(6)),
      camp('seven', profit(7)),
      camp('none', null)
    ])
    expect(nextUp(rows).map((r) => r.id)).toEqual(['five', 'six', 'seven'])
    expect(nextUp(rows, 9).map((r) => r.id)).toEqual(['five', 'six', 'seven', 'kept'])
    expect(nextUp(rowsOf([camp('none', null)]))).toEqual([])
  })
})
