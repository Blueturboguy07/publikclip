// @vitest-environment jsdom
// Independent fast-check property tests and realistic whole-page paste tests for PC-APP1 to PC-APP4.
import React from 'react'
import { cleanup, fireEvent, render, within } from '@testing-library/react'
import fc from 'fast-check'
import { afterEach, describe, expect, it } from 'vitest'
import { PastedCampaignSheet } from '../src/components/PastedCampaignSheet'
import { readPastedTerms } from '../src/desk/pastedCampaign'
import { installJsdomPolyfills } from './wire/ui-kit'

installJsdomPolyfills()

const SEED = 20261228
const FC_OPTS = { seed: SEED, numRuns: 60 }

const MONTHS_FULL = [
  'January', 'February', 'March', 'April', 'May', 'June',
  'July', 'August', 'September', 'October', 'November', 'December'
] as const
const MONTHS_SHORT = [
  'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
  'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'
] as const

function daysInMonth(year: number, month: number): number {
  return new Date(Date.UTC(year, month, 0)).getUTCDate()
}

function pad2(n: number): string {
  return String(n).padStart(2, '0')
}

function groupThousands(n: number): string {
  return n.toLocaleString('en-US')
}

afterEach(() => {
  cleanup()
})

describe('PC-APP1 to PC-APP4: Pasted campaign text reader and manual-edit dominance', () => {
  it('PC-APP1: explicit labels on the same line or immediately following line fill fields deterministically, and conflicting or valid-plus-unreadable values leave fields empty', () => {
    const cpmArb = fc.integer({ min: 50, max: 2500 }).map((cents) => Number((cents / 100).toFixed(2)))
    const viewsArb = fc.integer({ min: 100, max: 500_000 })
    const capArb = fc.integer({ min: 10, max: 5000 })
    const budgetArb = fc.integer({ min: 100, max: 250_000 })

    fc.assert(
      fc.property(
        cpmArb,
        viewsArb,
        capArb,
        budgetArb,
        fc.boolean(),
        (cpm, views, cap, budget, nextLine) => {
          const sep = nextLine ? '\n' : ' '
          const text = [
            `CPM:${sep}$${cpm.toFixed(2)}`,
            `Minimum views:${sep}${groupThousands(views)}`,
            `Cap per post:${sep}$${groupThousands(cap)}`,
            `Budget left:${sep}$${groupThousands(budget)}`,
            `End date:${sep}2027-08-19`
          ].join('\n')

          const first = readPastedTerms(text)
          const second = readPastedTerms(text)
          expect(first).toEqual(second)
          expect(first.cpm).toBe(String(cpm))
          expect(first.minViews).toBe(String(views))
          expect(first.cap).toBe(String(cap))
          expect(first.budget).toBe(String(budget))
          expect(first.end).toBe('2027-08-19')

          // Duplicate identical values still fill the field
          const dup = readPastedTerms(`${text}\nPay per 1,000 views: $${cpm.toFixed(2)}`)
          expect(dup.cpm).toBe(String(cpm))
        }
      ),
      FC_OPTS
    )

    // Conflicting values or valid + unreadable leave field empty
    fc.assert(
      fc.property(
        cpmArb,
        cpmArb,
        viewsArb,
        viewsArb,
        fc.constantFrom('TBD', 'varies', 'ask in discord', 'EUR 5'),
        (c1, c2, v1, v2, unreadable) => {
          fc.pre(c1 !== c2 && v1 !== v2)
          const conflict = readPastedTerms([
            `CPM: $${c1}`,
            `Pay per 1,000 views: $${c2}`,
            `Minimum views: ${v1}`,
            `Min views: ${v2}`
          ].join('\n'))
          expect(conflict.cpm).toBe('')
          expect(conflict.minViews).toBe('')

          const mixed = readPastedTerms([
            `CPM: $${c1}`,
            `CPM: ${unreadable}`,
            `Minimum views: ${v1}`,
            `Minimum views: ${unreadable}`
          ].join('\n'))
          expect(mixed.cpm).toBe('')
          expect(mixed.minViews).toBe('')
        }
      ),
      FC_OPTS
    )
  })

  it('PC-APP1: a value typed or changed by the user in the sheet is never overwritten by subsequent pasted text', () => {
    const { container } = render(
      React.createElement(PastedCampaignSheet, { onClose: () => {}, onSaved: () => {} })
    )
    const dialog = within(container).getByRole('dialog', { name: 'Add a campaign' })
    const brief = within(dialog).getByLabelText('Campaign text') as HTMLTextAreaElement
    const title = within(dialog).getByLabelText('Title') as HTMLInputElement
    const cpm = within(dialog).getByLabelText('Pay per 1,000 views ($)') as HTMLInputElement
    const minViews = within(dialog).getByLabelText('Minimum views') as HTMLInputElement
    const cap = within(dialog).getByLabelText('Cap per post ($)') as HTMLInputElement
    const budget = within(dialog).getByLabelText('Budget left ($)') as HTMLInputElement
    const end = within(dialog).getByLabelText('End date') as HTMLInputElement
    const footage = within(dialog).getByLabelText(/Footage links/i) as HTMLTextAreaElement
    const yt = within(dialog).getByLabelText('YouTube') as HTMLInputElement
    const tt = within(dialog).getByLabelText('TikTok') as HTMLInputElement

    // Initial paste fills extracted values
    fireEvent.change(brief, {
      target: {
        value: [
          'Title: Extracted Title One',
          'Platforms: YouTube',
          'CPM: $2.00',
          'Minimum views: 1,000',
          'Cap per post: $100',
          'Budget left: $5,000',
          'End date: 2027-01-15',
          'Footage: https://drive.google.com/drive/folders/one'
        ].join('\n')
      }
    })
    expect(title.value).toBe('Extracted Title One')
    expect(cpm.value).toBe('2')
    expect(yt.checked).toBe(true)

    // User manually edits title, cpm, end, and platforms (leaving minViews, cap, budget, footage unedited)
    fireEvent.change(title, { target: { value: 'My Custom Title' } })
    fireEvent.change(cpm, { target: { value: '4.75' } })
    fireEvent.change(end, { target: { value: '2027-11-30' } })
    fireEvent.click(tt)
    expect(tt.checked).toBe(true)

    // Subsequent pastes with completely different values must NEVER overwrite user-edited fields,
    // while unedited fields still update from the new paste.
    fc.assert(
      fc.property(
        fc.integer({ min: 1, max: 50 }),
        fc.integer({ min: 2000, max: 90000 }),
        fc.integer({ min: 200, max: 1500 }),
        fc.integer({ min: 6000, max: 50000 }),
        (newCpm, newMin, newCap, newBudget) => {
          fireEvent.change(brief, {
            target: {
              value: [
                `Title: Overwrite Attempt ${newCpm}`,
                'Platforms: Instagram',
                `CPM: $${newCpm}`,
                `Minimum views: ${newMin}`,
                `Cap per post: $${newCap}`,
                `Budget left: $${newBudget}`,
                'End date: 2028-04-01',
                `Footage: https://youtube.com/watch?v=clip${newCpm}`
              ].join('\n')
            }
          })
          // Manually edited fields are untouched
          expect(title.value).toBe('My Custom Title')
          expect(cpm.value).toBe('4.75')
          expect(end.value).toBe('2027-11-30')
          expect(yt.checked).toBe(true)
          expect(tt.checked).toBe(true)
          // Unedited fields reflect the latest paste
          expect(minViews.value).toBe(String(newMin))
          expect(cap.value).toBe(String(newCap))
          expect(budget.value).toBe(String(newBudget))
          expect(footage.value).toBe(`https://youtube.com/watch?v=clip${newCpm}`)
        }
      ),
      { seed: SEED, numRuns: 20 }
    )
  })

  it('PC-APP2: extracts title from explicit labels or leading non-generic markdown heading, ignores generic headings and oversized titles, parses supported platforms and rejects unsupported ones, and extracts labelled footage links', () => {
    const titleLabelArb = fc.constantFrom('Title', 'Campaign', 'Campaign name', 'Campaign title')
    const safeTitleArb = fc
      .stringOf(fc.constantFrom(...'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 -'.split('')), { minLength: 4, maxLength: 50 })
      .map((s) => s.trim())
      .filter((s) => s.length >= 4 && !/^(rules|brief|overview|campaign|details|requirements|campaign rules|campaign brief|campaign overview|campaign details)$/i.test(s))

    fc.assert(
      fc.property(titleLabelArb, safeTitleArb, fc.boolean(), (label, title, useHeading) => {
        const text = useHeading ? `# ${title}\nCPM: $2` : `${label}: ${title}\nCPM: $2`
        expect(readPastedTerms(text).title).toBe(title)
      }),
      FC_OPTS
    )

    // Generic markdown headings and titles > 200 code points are ignored
    for (const generic of ['Rules', 'Brief', 'Overview', 'Campaign', 'Requirements', 'Campaign Brief']) {
      expect(readPastedTerms(`# ${generic}\nCPM: $2`).title).toBe('')
    }
    expect(readPastedTerms(`Title: ${'A'.repeat(201)}`).title).toBe('')

    // Supported platforms in any subset, ordering, alias, and separator
    const platformEntries: Array<[string, 'youtube' | 'instagram' | 'tiktok']> = [
      ['YouTube', 'youtube'],
      ['YouTube Shorts', 'youtube'],
      ['Instagram', 'instagram'],
      ['Instagram Reels', 'instagram'],
      ['TikTok', 'tiktok']
    ]
    const sepArb = fc.constantFrom(', ', ' / ', ' | ', ' & ', ' + ', ' and ', ', and ')
    const platLabelArb = fc.constantFrom('Platforms', 'Platform', 'Allowed platforms', 'Posting platforms')

    fc.assert(
      fc.property(
        platLabelArb,
        fc.shuffledSubarray(platformEntries, { minLength: 1, maxLength: 3 }),
        sepArb,
        (label, chosen, sep) => {
          const text = `${label}: ${chosen.map(([name]) => name).join(sep)}`
          const expected = [...new Set(chosen.map(([, id]) => id))].sort()
          expect([...readPastedTerms(text).platforms].sort()).toEqual(expected)
        }
      ),
      FC_OPTS
    )

    // Any unsupported platform leaves platforms empty
    for (const bad of ['YouTube, Facebook', 'Twitch', 'X, TikTok', 'Snapchat Reels', 'YouTube and LinkedIn']) {
      expect(readPastedTerms(`Platforms: ${bad}`).platforms).toEqual([])
    }

    // Footage links from labelled sections (plain and markdown) while ignoring non-web or credential links
    const footageText = [
      'Source footage:',
      '- [Episode 12](https://drive.google.com/drive/folders/ep12)',
      '- https://www.youtube.com/watch?v=dQw4w9WgXcQ',
      '- https://user:secret@example.com/private.mp4',
      '- ftp://files.example.com/raw.mov',
      'Rules: Keep clips under 45 seconds.'
    ].join('\n')
    expect(readPastedTerms(footageText).footage).toBe(
      'https://drive.google.com/drive/folders/ep12\nhttps://www.youtube.com/watch?v=dQw4w9WgXcQ'
    )
  })

  it('PC-APP3: parses valid CPM, minimum views, per-post/clip cap, and remaining budget across decimal, grouped-thousands, K/M, and USD formats; rejects ranges, foreign currencies, total budget, bare cap, and different-basis ratios', () => {
    const cpmLabelArb = fc.constantFrom('CPM', 'Pay per 1,000 views', 'Rate per 1,000 views')
    const minLabelArb = fc.constantFrom('Minimum views', 'Min views', 'Views required', 'Views needed')
    const capLabelArb = fc.constantFrom('Cap per post', 'Cap per clip', 'Max payout per post', 'Max payout per clip', 'Post cap', 'Clip cap')
    const budgetLabelArb = fc.constantFrom('Budget left', 'Remaining budget', 'Budget remaining', 'Remaining campaign budget')

    fc.assert(
      fc.property(
        cpmLabelArb,
        minLabelArb,
        capLabelArb,
        budgetLabelArb,
        fc.integer({ min: 50, max: 1500 }),
        fc.integer({ min: 1, max: 250 }),
        fc.integer({ min: 50, max: 5000 }),
        fc.integer({ min: 1, max: 500 }),
        fc.constantFrom('$', 'USD ', 'USD $', ''),
        fc.constantFrom('', ' USD'),
        (cpmL, minL, capL, budL, cpmCents, minK, capAmt, budK, pre, post) => {
          const cpmVal = Number((cpmCents / 100).toFixed(2))
          const money = (s: string) => `${pre}${s}${post}`
          const text = [
            `${cpmL}: ${money(cpmVal.toFixed(2))}`,
            `${minL}: ${minK}K`,
            `${capL}: ${money(groupThousands(capAmt))}`,
            `${budL}: ${money(`${budK}k`)}`
          ].join('\n')

          const out = readPastedTerms(text)
          expect(out.cpm).toBe(String(cpmVal))
          expect(out.minViews).toBe(String(minK * 1000))
          expect(out.cap).toBe(String(capAmt))
          expect(out.budget).toBe(String(budK * 1000))
        }
      ),
      FC_OPTS
    )

    // Pay / Rate label with explicit "per 1,000 views" on the same line
    expect(readPastedTerms('Pay: $3.50 per 1,000 views').cpm).toBe('3.5')
    expect(readPastedTerms('Rate: $2.25 / 1,000 views').cpm).toBe('2.25')
    expect(readPastedTerms('Payout: USD 4.00 per 1000 views').cpm).toBe('4')

    // Ranges must leave fields empty
    fc.assert(
      fc.property(
        fc.integer({ min: 1, max: 10 }),
        fc.integer({ min: 11, max: 30 }),
        fc.constantFrom('-', ' - ', ' to '),
        (a, b, sep) => {
          const text = [
            `CPM: $${a}${sep}$${b}`,
            `Minimum views: ${a}k${sep}${b}k`,
            `Cap per post: $${a * 10}${sep}$${b * 10}`,
            `Budget left: $${a * 100}${sep}$${b * 100}`
          ].join('\n')
          const out = readPastedTerms(text)
          expect(out.cpm).toBe('')
          expect(out.minViews).toBe('')
          expect(out.cap).toBe('')
          expect(out.budget).toBe('')
        }
      ),
      FC_OPTS
    )

    // Foreign currencies must leave fields empty
    for (const fx of ['€3.00', '£4.50', 'CAD 5', '5 EUR', 'AUD $6', '₹500', '¥1000', 'GBP 10']) {
      const out = readPastedTerms([
        `CPM: ${fx}`,
        `Cap per post: ${fx}`,
        `Budget left: ${fx}`
      ].join('\n'))
      expect(out.cpm).toBe('')
      expect(out.cap).toBe('')
      expect(out.budget).toBe('')
    }

    // Total budget, bare cap, and ratios on a different basis must leave fields empty
    expect(readPastedTerms('Total budget: $50,000\nCampaign budget: $50,000\nBudget: $50,000').budget).toBe('')
    expect(readPastedTerms('Cap: $500\nMax payout: $500').cap).toBe('')
    expect(readPastedTerms('Pay: $10 per 10,000 views').cpm).toBe('')
    expect(readPastedTerms('Rate: $25 per post').cpm).toBe('')
    expect(readPastedTerms('Pay: $1 per 100 views').cpm).toBe('')
    expect(readPastedTerms('Minimum views: $5,000').minViews).toBe('')
    expect(readPastedTerms('Minimum views: 12.5').minViews).toBe('')
  })

  it('PC-APP3: money values marked with dollars are accepted for CPM, cap per post, and budget left', () => {
    const out = readPastedTerms([
      'CPM: 3.50 dollars',
      'Cap per post: 250 dollars',
      'Budget left: 10,000 dollars'
    ].join('\n'))
    expect(out.cpm).toBe('3.5')
    expect(out.cap).toBe('250')
    expect(out.budget).toBe('10000')
  })

  it('PC-APP1 PC-APP3: Pay or Rate label with value saying per 1,000 views on the immediately following line fills CPM', () => {
    expect(readPastedTerms('Pay:\n$3.00 per 1,000 views').cpm).toBe('3')
    expect(readPastedTerms('Rate:\n$2.50 / 1,000 views').cpm).toBe('2.5')
  })

  it('PC-APP4: accepts ISO dates, ISO timestamps with explicit timezone, and unambiguous written calendar dates; rejects invalid dates, slash dates, timezone-free timestamps, and relative dates', () => {
    const endLabelArb = fc.constantFrom('End date', 'Ends', 'Ends at', 'Ends on', 'Deadline')
    const yearArb = fc.integer({ min: 2026, max: 2031 })
    const monthArb = fc.integer({ min: 1, max: 12 })

    fc.assert(
      fc.property(
        endLabelArb,
        yearArb,
        monthArb,
        fc.integer({ min: 1, max: 31 }),
        fc.constantFrom('iso', 'isoZ', 'isoOffset', 'writtenFull', 'writtenShort', 'dayFirst'),
        (label, year, month, rawDay, fmt) => {
          const day = Math.min(rawDay, daysInMonth(year, month))
          const isoDate = `${year}-${pad2(month)}-${pad2(day)}`
          let rendered = isoDate
          let expected = isoDate
          if (fmt === 'isoZ') {
            rendered = `${isoDate}T23:59:00Z`
            expected = rendered
          } else if (fmt === 'isoOffset') {
            rendered = `${isoDate}T18:30:00-05:00`
            expected = rendered
          } else if (fmt === 'writtenFull') {
            rendered = `${MONTHS_FULL[month - 1]} ${day}, ${year}`
          } else if (fmt === 'writtenShort') {
            rendered = `${MONTHS_SHORT[month - 1]} ${day}, ${year}`
          } else if (fmt === 'dayFirst') {
            rendered = `${day} ${MONTHS_FULL[month - 1]} ${year}`
          }
          expect(readPastedTerms(`${label}: ${rendered}`).end).toBe(expected)
        }
      ),
      FC_OPTS
    )

    const rejectedDates = [
      '2026-02-30',
      '2025-02-29',
      '2026-04-31',
      '2026-13-01',
      'February 30, 2026',
      'April 31, 2026',
      '03/04/2026',
      '12/05/2026',
      '2026-08-15T18:00:00',
      'in 5 days',
      'tomorrow',
      'next Friday',
      '2 weeks left',
      'ends in 48 hours'
    ]
    for (const bad of rejectedDates) {
      expect(readPastedTerms(`End date: ${bad}`).end).toBe('')
    }
  })

  it('PC-APP1 PC-APP2 PC-APP3 PC-APP4: reads two realistic whole campaign pages as pasted by a person (one Promote.fun, one Try Shoot)', () => {
    const promoteFunPage = [
      '# Late Night Tech Podcast Season 4 Clips',
      'Promote.fun   Discover   My Campaigns   Payouts',
      'Verified Creator · Active Campaign',
      '',
      'Platforms: YouTube Shorts, TikTok',
      'Pay per 1,000 views: $2.75',
      'Minimum views: 10,000',
      'Cap per clip: $400',
      'Total budget: $50,000',
      'Budget left: $18,500',
      'End date: September 15, 2027',
      '',
      'About this campaign',
      'Cut sharp 25 to 55 second moments from our weekly founder interviews. Use clean bold subtitles,',
      'keep the opening hook punchy, and link our episode title in the description. Never add fake news',
      'overlays or misleading clickbait frames.',
      '',
      'Source footage:',
      '- [Episode 41 Raw Studio Feed](https://drive.google.com/drive/folders/late-night-ep41)',
      '- https://www.youtube.com/watch?v=techpod4100',
      '',
      'Join Campaign   Copy Link   Report Issue'
    ].join('\n')

    const pf = readPastedTerms(promoteFunPage)
    expect(pf).toEqual({
      title: 'Late Night Tech Podcast Season 4 Clips',
      platforms: ['youtube', 'tiktok'],
      cpm: '2.75',
      minViews: '10000',
      cap: '400',
      budget: '18500',
      end: '2027-09-15',
      footage: 'https://drive.google.com/drive/folders/late-night-ep41\nhttps://www.youtube.com/watch?v=techpod4100'
    })

    const tryShootPage = [
      'Try Shoot  |  Marketplace  |  Creator Dashboard',
      'Campaign title:',
      'Streetball Tour Summer Highlights',
      '',
      'Allowed platforms:',
      'Instagram Reels, TikTok, and YouTube Shorts',
      'CPM:',
      'USD $3.20',
      'Minimum views:',
      '5K',
      'Max payout per post:',
      '$250 USD',
      'Campaign budget:',
      '$40,000',
      'Remaining budget:',
      '$11.5K',
      'Deadline:',
      '2027-10-31T23:59:00Z',
      '',
      'Clip rules',
      'Show full play context from our outdoor tournament games. Keep audio clean and readable.',
      'Full sponsor guidelines: https://docs.google.com/document/d/streetball-rules-2027',
      '',
      'Raw footage:',
      'https://dropbox.com/sh/streetball-day1/raw',
      'https://vimeo.com/998877665',
      '',
      '© Try Shoot Inc.   Terms   Privacy'
    ].join('\n')

    const ts = readPastedTerms(tryShootPage)
    expect(ts).toEqual({
      title: 'Streetball Tour Summer Highlights',
      platforms: ['youtube', 'instagram', 'tiktok'],
      cpm: '3.2',
      minViews: '5000',
      cap: '250',
      budget: '11500',
      end: '2027-10-31T23:59:00Z',
      footage: 'https://dropbox.com/sh/streetball-day1/raw\nhttps://vimeo.com/998877665'
    })
  })
})
