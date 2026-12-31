// @vitest-environment jsdom
// Real bundled bot wire tests for UX509 (own footage) and UX510 (Clipster brief checklist).
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  askBot,
  assertRealHomeUntouched,
  snapshotRealHome
} from './desktop-bridge'
import { seedSmallBusiness, type SeededBusiness } from './seed-business'
import {
  clickWhenEnabled,
  closeRealApp,
  goToTab,
  openRealApp,
  waitForNewCall,
  type User
} from './ui-kit'

const unsupportedStreamLink = 'Link is on Twitch/Kick but is not a supported channel, VOD, highlight, or clip URL.'

let activeBiz: SeededBusiness | null = null

afterEach(async () => {
  await closeRealApp()
  if (activeBiz) {
    activeBiz.homes.cleanup()
    activeBiz = null
  }
})

function renderedSourceLinks(dlg: HTMLElement): string[] {
  return [...dlg.querySelectorAll<HTMLElement>('.ux-footage-url')]
    .map((el) => (el.textContent ?? '').trim())
    .filter(Boolean)
}

function campaignUserSources(statusJson: Record<string, unknown>, campaignId: string): string[] {
  const desk = statusJson.desk as { campaigns?: Array<{ id?: string; user_sources?: unknown }> } | undefined
  const camp = (desk?.campaigns ?? []).find((c) => c.id === campaignId)
  return Array.isArray(camp?.user_sources) ? camp.user_sources.map((s) => String(s)) : []
}

async function openRowSheet(user: User, title: string) {
  const rowBtn = await waitFor(() => {
    const items = [...document.querySelectorAll<HTMLElement>('ul.dk-rows > li')]
    const li = items.find((el) => (el.querySelector('strong')?.textContent ?? '').trim() === title)
    if (!li) throw new Error(`Row not found: ${title}`)
    return li.querySelector<HTMLButtonElement>('button.dk-row-main') ?? within(li).getAllByRole('button')[0]
  }, { timeout: 15_000 })
  await user.click(rowBtn)
  return await waitFor(() => {
    const dlg = document.querySelector<HTMLElement>('dialog[open]')
    if (!dlg) throw new Error('Sheet dialog not open')
    return dlg
  }, { timeout: 10_000 })
}

describe('UX509 and UX510 against the real bundled bot CLI', () => {
  it('runs real campaign-brief, bad link rejection, source-add, source-remove on Clipster, matches real YouTube bot answer, and omits brief on Vyro', async () => {
    const snap = snapshotRealHome()
    const biz = seedSmallBusiness()
    activeBiz = biz
    const { user, bridge } = await openRealApp({ homes: biz.homes })
    await goToTab(user, 'Campaigns')

    // 1. Open real Clipster campaign "Morning Tech Show" -> real campaign-brief runs and renders Stops.
    const prevBrief = bridge.of('campaign-brief').length
    const dlg = await openRowSheet(user, 'Morning Tech Show')
    const briefCall = await waitForNewCall(bridge, 'campaign-brief', prevBrief)
    expect(briefCall.answer.ok).toBe(true)
    expect(briefCall.args).toEqual(expect.arrayContaining(['--id', biz.campaigns.open_clipster]))
    await waitFor(() => {
      expect(dlg.textContent).toContain('What the brief asks')
      expect(dlg.textContent).toContain('Stops')
      expect(dlg.textContent).toContain('The full Clipster brief could not be read.')
    }, { timeout: 10_000 })

    // 2. UX509 bad link against real bot -> source-add fails with plain bot error and adds nothing.
    expect(dlg.textContent).toContain('Add your own footage')
    const input = within(dlg).getByRole('textbox') as HTMLInputElement
    const accountsPath = join(biz.homes.autoclipHome, 'accounts.yaml')
    const badStreamUrl = 'https://www.twitch.tv/settings/profile'
    const prevBadAdd = bridge.of('source-add').length
    await user.click(input)
    await user.paste(badStreamUrl)
    await clickWhenEnabled(user, () => within(dlg).getByRole('button', { name: /^Add$/i }))
    const badCall = await waitForNewCall(bridge, 'source-add', prevBadAdd)
    expect(badCall.answer).toMatchObject({ ok: false, code: 'unsupported', error: unsupportedStreamLink })
    await waitFor(() => {
      const statuses = within(dlg).getAllByRole('status')
      expect(statuses.some((s) => s.textContent?.includes(unsupportedStreamLink))).toBe(true)
    }, { timeout: 10_000 })
    expect(renderedSourceLinks(dlg)).toEqual([])
    expect(within(dlg).queryByRole('button', { name: /^Remove$/i })).toBeNull()
    expect(readFileSync(accountsPath, 'utf8')).not.toContain(badStreamUrl)

    // 3. UX509 direct video link -> accepted offline, saved, listed in fresh status, and removable from sheet.
    const directUrl = 'https://example.com/clip.mp4'
    const prevDirectAdd = bridge.of('source-add').length
    await user.clear(input)
    await user.paste(directUrl)
    await clickWhenEnabled(user, () => within(dlg).getByRole('button', { name: /^Add$/i }))
    const directAdd = await waitForNewCall(bridge, 'source-add', prevDirectAdd)
    expect(directAdd.answer).toMatchObject({ ok: true, url: directUrl, check: { kind: 'direct_file' } })
    expect(directAdd.args).toEqual(expect.arrayContaining(['--campaign-id', biz.campaigns.open_clipster, '--url', directUrl]))
    expect(readFileSync(accountsPath, 'utf8')).toContain(directUrl)
    expect(campaignUserSources((await askBot(biz.homes, 'status')).json, biz.campaigns.open_clipster)).toEqual([directUrl])
    await waitFor(() => {
      expect(renderedSourceLinks(dlg)).toEqual([directUrl])
      expect(within(dlg).getByRole('button', { name: /^Remove$/i })).toBeTruthy()
      const statuses = within(dlg).getAllByRole('status')
      expect(statuses.some((s) => /Added/i.test(s.textContent ?? ''))).toBe(true)
    }, { timeout: 10_000 })

    // 4. UX509 remove direct link -> real source-remove succeeds and removes link from sheet and storage.
    const prevDirectRemove = bridge.of('source-remove').length
    await clickWhenEnabled(user, () => within(dlg).getByRole('button', { name: /^Remove$/i }))
    const directRemove = await waitForNewCall(bridge, 'source-remove', prevDirectRemove)
    expect(directRemove.answer).toMatchObject({ ok: true, url: directUrl })
    expect(directRemove.args).toEqual(expect.arrayContaining(['--campaign-id', biz.campaigns.open_clipster, '--url', directUrl]))
    expect(readFileSync(accountsPath, 'utf8')).not.toContain(directUrl)
    expect(campaignUserSources((await askBot(biz.homes, 'status')).json, biz.campaigns.open_clipster)).toEqual([])
    await waitFor(() => {
      expect(renderedSourceLinks(dlg)).toEqual([])
      expect(within(dlg).queryByRole('button', { name: /^Remove$/i })).toBeNull()
      const statuses = within(dlg).getAllByRole('status')
      expect(statuses.some((s) => /Removed/i.test(s.textContent ?? ''))).toBe(true)
    }, { timeout: 10_000 })

    // 5. UX509 YouTube link -> app reflects exactly what the real bot answered (success or plain refusal).
    const ytUrl = 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'
    await user.clear(input)
    await user.paste(ytUrl)
    const prevYtAdd = bridge.of('source-add').length
    await clickWhenEnabled(user, () => within(dlg).getByRole('button', { name: /^Add$/i }))
    const ytCall = await waitForNewCall(bridge, 'source-add', prevYtAdd, 30_000)
    expect(ytCall.args).toEqual(expect.arrayContaining(['--campaign-id', biz.campaigns.open_clipster, '--url', ytUrl]))
    expect(typeof ytCall.answer.ok).toBe('boolean')

    if (ytCall.answer.ok) {
      await waitFor(() => {
        expect(renderedSourceLinks(dlg)).toEqual([ytUrl])
        expect(within(dlg).getByRole('button', { name: /^Remove$/i })).toBeTruthy()
        const statuses = within(dlg).getAllByRole('status')
        expect(statuses.some((s) => /Added/i.test(s.textContent ?? ''))).toBe(true)
      }, { timeout: 10_000 })
      expect(readFileSync(accountsPath, 'utf8')).toContain(ytUrl)
      expect(campaignUserSources((await askBot(biz.homes, 'status')).json, biz.campaigns.open_clipster)).toEqual([ytUrl])

      const prevYtRem = bridge.of('source-remove').length
      await clickWhenEnabled(user, () => within(dlg).getByRole('button', { name: /^Remove$/i }))
      const ytRem = await waitForNewCall(bridge, 'source-remove', prevYtRem)
      expect(ytRem.answer).toMatchObject({ ok: true, url: ytUrl })
      await waitFor(() => {
        expect(renderedSourceLinks(dlg)).toEqual([])
        expect(within(dlg).queryByRole('button', { name: /^Remove$/i })).toBeNull()
        const statuses = within(dlg).getAllByRole('status')
        expect(statuses.some((s) => /Removed/i.test(s.textContent ?? ''))).toBe(true)
      }, { timeout: 10_000 })
      expect(readFileSync(accountsPath, 'utf8')).not.toContain(ytUrl)
      expect(campaignUserSources((await askBot(biz.homes, 'status')).json, biz.campaigns.open_clipster)).toEqual([])
    } else {
      const checkReason =
        ytCall.answer.check && typeof ytCall.answer.check === 'object'
          ? String((ytCall.answer.check as { reason?: unknown }).reason ?? '').trim()
          : ''
      const expectedError = String(ytCall.answer.error ?? checkReason).trim()
      expect(expectedError.length).toBeGreaterThan(0)
      expect(expectedError).not.toContain('[object Object]')
      await waitFor(() => {
        const statuses = within(dlg).getAllByRole('status')
        expect(statuses.some((s) => s.textContent?.includes(expectedError))).toBe(true)
      }, { timeout: 10_000 })
      expect(renderedSourceLinks(dlg)).toEqual([])
      expect(within(dlg).queryByRole('button', { name: /^Remove$/i })).toBeNull()
      expect(readFileSync(accountsPath, 'utf8')).not.toContain(ytUrl)
      expect(campaignUserSources((await askBot(biz.homes, 'status')).json, biz.campaigns.open_clipster)).toEqual([])
    }

    // 6. Close sheet and open real Vyro campaign "Finance Weekly Clips": own footage shown, What the brief asks omitted, no campaign-brief call.
    await user.keyboard('{Escape}')
    await waitFor(() => expect(document.querySelector('dialog[open]')).toBeNull())
    const briefCountBeforeVyro = bridge.of('campaign-brief').length
    const vyroDlg = await openRowSheet(user, 'Finance Weekly Clips')
    expect(vyroDlg.textContent).toContain('Add your own footage')
    expect(vyroDlg.textContent).not.toContain('What the brief asks')
    expect(bridge.of('campaign-brief')).toHaveLength(briefCountBeforeVyro)

    await bridge.waitForIdle()
    assertRealHomeUntouched(snap)
  }, 90_000)

  it('persists two footage links in order across restart, excludes a refused link, and removing one leaves only the other', async () => {
    const snap = snapshotRealHome()
    const biz = seedSmallBusiness()
    activeBiz = biz
    const accountsPath = join(biz.homes.autoclipHome, 'accounts.yaml')
    const first = await openRealApp({ homes: biz.homes })
    await goToTab(first.user, 'Campaigns')

    // Offline-accepted links (Dropbox file + Google Drive file) and an offline-refused Kick settings link.
    const url1 = 'https://www.dropbox.com/scl/fi/abc123def456/clip-one.mp4?rlkey=xyz789&dl=0'
    const url2 = 'https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz012345/view?usp=sharing'
    const refusedUrl = 'https://www.kick.com/settings/profile'

    const dlg1 = await openRowSheet(first.user, 'Morning Tech Show')
    const input = within(dlg1).getByRole('textbox') as HTMLInputElement

    // Add first valid link (Dropbox file, no outside network lookup).
    const prevAdd1 = first.bridge.of('source-add').length
    await first.user.click(input)
    await first.user.paste(url1)
    await clickWhenEnabled(first.user, () => within(dlg1).getByRole('button', { name: /^Add$/i }))
    const add1 = await waitForNewCall(first.bridge, 'source-add', prevAdd1)
    expect(add1.answer).toMatchObject({ ok: true, url: url1, check: { kind: 'dropbox' } })
    await waitFor(() => {
      expect(renderedSourceLinks(dlg1)).toEqual([url1])
    }, { timeout: 10_000 })

    // Try a refused link: bot rejects it with plain text and it never enters the list or storage.
    const prevBad = first.bridge.of('source-add').length
    await first.user.clear(input)
    await first.user.paste(refusedUrl)
    await clickWhenEnabled(first.user, () => within(dlg1).getByRole('button', { name: /^Add$/i }))
    expect((await waitForNewCall(first.bridge, 'source-add', prevBad)).answer).toMatchObject({
      ok: false, code: 'unsupported', error: unsupportedStreamLink
    })
    await waitFor(() => {
      const statuses = within(dlg1).getAllByRole('status')
      expect(statuses.some((s) => s.textContent?.includes(unsupportedStreamLink))).toBe(true)
    }, { timeout: 10_000 })
    expect(renderedSourceLinks(dlg1)).toEqual([url1])
    expect(readFileSync(accountsPath, 'utf8')).not.toContain(refusedUrl)
    expect(campaignUserSources((await askBot(biz.homes, 'status')).json, biz.campaigns.open_clipster)).toEqual([url1])

    // Add second valid link (Google Drive file, no outside network lookup).
    const prevAdd2 = first.bridge.of('source-add').length
    await first.user.clear(input)
    await first.user.paste(url2)
    await clickWhenEnabled(first.user, () => within(dlg1).getByRole('button', { name: /^Add$/i }))
    const add2 = await waitForNewCall(first.bridge, 'source-add', prevAdd2)
    expect(add2.answer).toMatchObject({ ok: true, url: url2, check: { kind: 'gdrive_file' } })
    await waitFor(() => {
      expect(renderedSourceLinks(dlg1)).toEqual([url1, url2])
      expect(within(dlg1).getAllByRole('button', { name: /^Remove$/i })).toHaveLength(2)
    }, { timeout: 10_000 })
    expect(campaignUserSources((await askBot(biz.homes, 'status')).json, biz.campaigns.open_clipster)).toEqual([url1, url2])
    await first.bridge.waitForIdle()

    // Restart 1: both links remain in original order [url1, url2], and the refused link never shows.
    await closeRealApp()
    const second = await openRealApp({ homes: biz.homes })
    await goToTab(second.user, 'Campaigns')
    const dlg2 = await openRowSheet(second.user, 'Morning Tech Show')

    await waitFor(() => {
      expect(renderedSourceLinks(dlg2)).toEqual([url1, url2])
      expect(within(dlg2).getAllByRole('button', { name: /^Remove$/i })).toHaveLength(2)
    }, { timeout: 10_000 })
    const body2 = dlg2.textContent ?? ''
    expect(body2.indexOf(url1)).toBeLessThan(body2.indexOf(url2))
    expect(body2).not.toContain(refusedUrl)

    // Remove the first link (url1): only url2 remains.
    const removeButtons = within(dlg2).getAllByRole('button', { name: /^Remove$/i })
    const prevRem = second.bridge.of('source-remove').length
    await clickWhenEnabled(second.user, removeButtons[0])
    const remCall = await waitForNewCall(second.bridge, 'source-remove', prevRem)
    expect(remCall.answer).toMatchObject({ ok: true, url: url1 })
    expect(remCall.args).toEqual(expect.arrayContaining(['--campaign-id', biz.campaigns.open_clipster, '--url', url1]))
    await waitFor(() => {
      expect(renderedSourceLinks(dlg2)).toEqual([url2])
      expect(within(dlg2).getAllByRole('button', { name: /^Remove$/i })).toHaveLength(1)
    }, { timeout: 10_000 })
    expect(campaignUserSources((await askBot(biz.homes, 'status')).json, biz.campaigns.open_clipster)).toEqual([url2])
    expect(readFileSync(accountsPath, 'utf8')).not.toContain(url1)
    expect(readFileSync(accountsPath, 'utf8')).toContain(url2)
    await second.bridge.waitForIdle()

    // Restart 2: removing url1 persisted, leaving only url2 (and still no refusedUrl).
    await closeRealApp()
    const third = await openRealApp({ homes: biz.homes })
    await goToTab(third.user, 'Campaigns')
    const dlg3 = await openRowSheet(third.user, 'Morning Tech Show')

    await waitFor(() => {
      expect(renderedSourceLinks(dlg3)).toEqual([url2])
      expect(within(dlg3).getAllByRole('button', { name: /^Remove$/i })).toHaveLength(1)
    }, { timeout: 10_000 })
    expect(dlg3.textContent).not.toContain(url1)
    expect(dlg3.textContent).not.toContain(refusedUrl)

    await third.bridge.waitForIdle()
    assertRealHomeUntouched(snap)
  }, 90_000)
})
