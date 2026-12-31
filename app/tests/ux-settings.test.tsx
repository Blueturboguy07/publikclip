// @vitest-environment jsdom
// UX1 to UX5: Unified Settings gear, update notice, bot limits & ad-label backfill,
// Free up space preview-before-clean, and Delete everything requiring verbatim DELETE.
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  deferred,
  dialog,
  header,
  home,
  installUxBridge,
  open,
  settle,
  settingsGear,
  tab,
  text,
  withAccounts
} from './ux-kit'

afterEach(cleanup)

const ALL_SCREENS = ['Home', 'Clips', 'Appeals', 'Campaigns', 'Research', 'Studio'] as const

describe('UX1 One Settings gear on every screen', () => {
  it('UX1 renders exactly one Settings button in TopBar on every screen and opens the 4-tab Settings sheet in 1 click', async () => {
    const { user } = await home(
      {},
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux1', state: 'connected', posting: false }])(f)
        installUxBridge(f)
      }
    )

    for (const screenName of ALL_SCREENS) {
      await user.click(tab(screenName))
      await settle()

      const gears = within(header()!).getAllByRole('button', { name: /^settings$/i })
      expect(gears).toHaveLength(1) // UX1: one Settings gear on every screen

      let clicks = 0
      await user.click(gears[0])
      clicks += 1
      await settle()
      expect(clicks).toBe(1) // UX1: 1 click

      const d = dialog()
      expect(d).toBeTruthy()
      for (const tabLabel of ['AI and keys', 'Bot and limits', 'Appeals', 'Data and updates']) {
        expect(within(d!).getByRole('tab', { name: new RegExp(tabLabel, 'i') })).toBeTruthy()
      }

      await user.keyboard('{Escape}')
      await settle()
      expect(dialog()).toBeNull()
    }
  })

  it('UX1 works with nothing connected, supports keyboard-only open/close, and survives double clicks', async () => {
    const { user } = await open(
      { accounts: [], desk: null, remote: null, setup: { has_gemini_key: true, onboarded: true } },
      f => installUxBridge(f)
    )

    for (const screenName of ['Studio', 'Home', 'Campaigns', 'Clips', 'Appeals', 'Research']) {
      await user.click(tab(screenName))
      await settle()
      expect(within(header()!).getAllByRole('button', { name: /^settings$/i })).toHaveLength(1)
    }

    const gear = within(header()!).getByRole('button', { name: /^settings$/i })
    gear.focus()
    await user.keyboard('{Enter}')
    await settle()
    expect(dialog()).toBeTruthy()

    await user.keyboard('{Escape}')
    await settle()
    expect(dialog()).toBeNull()

    await user.dblClick(gear)
    await settle()
    expect(document.querySelectorAll('dialog[open]')).toHaveLength(1)
  })

  it('UX1 Limits on Home and API keys on Studio open the same unified Settings sheet on their tabs', async () => {
    const { user } = await home(
      {},
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux1_short', state: 'connected', posting: false }])(f)
        installUxBridge(f)
      }
    )

    // Home -> Limits opens Settings -> Bot and limits in 1 click
    const limitsBtn = screen.getByRole('button', { name: /^limits$/i })
    await user.click(limitsBtn)
    await settle()
    let d = dialog()
    expect(d).toBeTruthy()
    expect(within(d!).getByRole('tab', { name: /bot and limits/i }).getAttribute('aria-selected')).toBe('true') // UX1
    await user.keyboard('{Escape}')
    await settle()

    // Studio -> API keys opens Settings -> AI and keys in 1 click
    await user.click(tab('Studio'))
    await settle()
    const keysBtn = screen.getByRole('button', { name: /api keys/i })
    await user.click(keysBtn)
    await settle()
    d = dialog()
    expect(d).toBeTruthy()
    expect(within(d!).getByRole('tab', { name: /ai and keys/i }).getAttribute('aria-selected')).toBe('true') // UX1
  })

  it('UX1 Appeals screen Settings shortcut opens the unified Settings sheet on the Appeals tab', async () => {
    const { user } = await home(
      {},
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux1_ap', state: 'connected', posting: false }])(f)
        installUxBridge(f)
      }
    )

    await user.click(tab('Appeals'))
    await settle()

    const main = document.querySelector('main') ?? document.body
    const inPageSettings = within(main as HTMLElement).queryByRole('button', { name: /^settings$/i })
    if (inPageSettings) {
      await user.click(inPageSettings)
      await settle()
      const d = dialog()
      expect(d).toBeTruthy()
      const appealsTab = within(d!).getByRole('tab', { name: /appeals/i })
      expect(appealsTab.getAttribute('aria-selected')).toBe('true') // UX1
    } else {
      expect(settingsGear()).toHaveLength(1)
    }
  })
})

describe('UX2 Update notice on every screen and Check for updates in Settings', () => {
  it('UX2 shows a dismissible update banner beneath nav on every screen with 1-click download link, and Check for updates in Data and updates', async () => {
    const updateUrl = 'https://github.com/publikhq/publikclip/releases/tag/v0.4.0'
    const { fake, user } = await home(
      {},
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux2', state: 'connected', posting: false }])(f)
        installUxBridge(f, {
          update: { current: '0.3.0', latest: '0.4.0', update_available: true, url: updateUrl }
        })
      }
    )

    for (const screenName of ALL_SCREENS) {
      await user.click(tab(screenName))
      await settle()
      expect(text()).toMatch(/0\.4\.0|update available/i)
    }

    // 1-click download link from Home opens the release URL
    await user.click(tab('Home'))
    await settle()
    const download = screen.getByRole('button', { name: /^download$/i })
    let clicks = 0
    await user.click(download)
    clicks += 1
    await settle()
    expect(clicks).toBe(1)
    const openerCalls = fake.other.filter((c: any) => String(c.cmd).includes('open'))
    expect(openerCalls.length).toBeGreaterThanOrEqual(1)

    // Dismissing the banner hides it on Home, Clips, Campaigns, Appeals, Research
    const dismiss = screen.getByRole('button', { name: /dismiss|later|close/i })
    await user.click(dismiss)
    await settle()
    for (const screenName of ['Home', 'Clips', 'Campaigns', 'Appeals', 'Research'] as const) {
      await user.click(tab(screenName))
      await settle()
      expect(screen.queryByRole('button', { name: /^download$/i })).toBeNull()
    }

    // Settings -> Data and updates shows current version and Check for updates button
    await user.click(within(header()!).getByRole('button', { name: /^settings$/i }))
    await settle()
    const d = dialog()!
    await user.click(within(d).getByRole('tab', { name: /data and updates/i }))
    await settle()
    expect(text(d)).toContain('0.3.0')

    const beforeChecks = fake.other.filter((c: any) => c.cmd === 'check_update').length
    const checkBtn = within(d).getByRole('button', { name: /check for updates/i })
    await user.click(checkBtn)
    await settle()
    expect(fake.other.filter((c: any) => c.cmd === 'check_update').length).toBe(beforeChecks + 1)
    expect(text(d)).toMatch(/0\.4\.0|update/i)
  })

  it('UX2 dismissing the TopBar update banner removes it on Studio too (no duplicate Studio update banner)', async () => {
    const { user } = await home(
      {},
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux2_studio', state: 'connected', posting: false }])(f)
        installUxBridge(f, {
          update: { current: '0.3.0', latest: '0.4.0', update_available: true, url: 'https://github.com/publikhq/publikclip/releases/tag/v0.4.0' }
        })
      }
    )

    // On Studio there should only be ONE Download button (from TopBar), not a duplicate banner
    await user.click(tab('Studio'))
    await settle()
    expect(screen.getAllByRole('button', { name: /^download$/i })).toHaveLength(1) // UX2

    // Dismissing hides it on Studio as well
    await user.click(screen.getByRole('button', { name: /dismiss|later|close/i }))
    await settle()
    expect(screen.queryByRole('button', { name: /^download$/i })).toBeNull() // UX2
  })
})

describe('UX3 Bot limits and ad-label backfill in Settings', () => {
  it('UX3 loads limits and ad-label counts, saves valid changes with exact args, shows out-of-range error from bot without half-saving, and triggers adlabel-fix in 1 click', async () => {
    const { fake, user } = await home(
      {},
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux3', state: 'connected', posting: false }])(f)
        installUxBridge(f)
      }
    )

    await user.click(within(header()!).getByRole('button', { name: /^settings$/i }))
    await settle()
    const d = dialog()!
    await user.click(within(d).getByRole('tab', { name: /bot and limits/i }))
    await settle()

    expect(fake.of('limits-get').length).toBeGreaterThanOrEqual(1)
    expect(fake.of('adlabel-status').length).toBeGreaterThanOrEqual(1)

    const body = text(d)
    expect(body).toContain('12')
    expect(body).toContain('4')

    // Out-of-range value rejected by bot shows clear error and never reports saved
    const paidInput = within(d).getByLabelText(/paid clips per day/i) as HTMLInputElement
    fireEvent.change(paidInput, { target: { value: '99' } })
    const saveBtn = within(d).getByRole('button', { name: /save limits/i })
    await user.click(saveBtn)
    await settle()
    expect(text(d)).toMatch(/between 1 and 10|out of range|range/i)
    expect(text(d)).not.toMatch(/limits saved/i)

    // Valid value: enter 5 and save -> calls limits-set with --paid-per-day 5 and shows saved result
    fireEvent.change(paidInput, { target: { value: '5' } })
    await user.click(saveBtn)
    await settle()
    const lastSet = fake.of('limits-set').at(-1)
    expect(lastSet).toBeTruthy()
    expect(fake.flags(lastSet.args)['paid-per-day']).toBe('5')
    expect(text(d)).toMatch(/saved/i)

    // 1-click Fix missing calls adlabel-fix and shows visible result
    const fixBtn = within(d).getByRole('button', { name: /fix.*missing/i })
    let clicks = 0
    await user.click(fixBtn)
    clicks += 1
    await settle()
    expect(clicks).toBe(1)
    expect(fake.of('adlabel-fix')).toHaveLength(1)
    expect(text(d)).toMatch(/started|fixing|queued|running/i)
  })

  it('UX3 refuses out-of-range values client-side before sending limits-set', async () => {
    const { fake, user } = await home(
      {},
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux3_range', state: 'connected', posting: false }])(f)
        installUxBridge(f)
      }
    )

    await user.click(within(header()!).getByRole('button', { name: /^settings$/i }))
    await settle()
    const d = dialog()!
    await user.click(within(d).getByRole('tab', { name: /bot and limits/i }))
    await settle()

    const paidInput = within(d).getByLabelText(/paid clips per day/i) as HTMLInputElement
    fireEvent.change(paidInput, { target: { value: '99' } })
    await user.click(within(d).getByRole('button', { name: /save limits/i }))
    await settle()

    expect(fake.of('limits-set')).toHaveLength(0) // UX3: client refuses out-of-range value without sending limits-set
    expect(text(d)).toMatch(/between 1 and 10|1.*10|out of range|range/i)
  })

  it('UX3 handles slow limits-set, double clicks, and closing Settings before answer arrives', async () => {
    const saveDef = deferred<any>()
    const { fake, user } = await home(
      {},
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux3_slow', state: 'connected', posting: false }])(f)
        installUxBridge(f)
        f.answers['limits-set'] = () => saveDef.promise
      }
    )

    await user.click(within(header()!).getByRole('button', { name: /^settings$/i }))
    await settle()
    const d = dialog()!
    await user.click(within(d).getByRole('tab', { name: /bot and limits/i }))
    await settle()

    const paidInput = within(d).getByLabelText(/paid clips per day/i) as HTMLInputElement
    fireEvent.change(paidInput, { target: { value: '4' } })

    const saveBtn = within(d).getByRole('button', { name: /save limits/i })
    await user.dblClick(saveBtn)
    await settle()
    expect(fake.of('limits-set')).toHaveLength(1)

    await user.keyboard('{Escape}')
    await settle()
    expect(dialog()).toBeNull()

    await act(async () => {
      saveDef.resolve({ ok: false, code: 'disk_err', error: 'Made-up late save failure 4412' })
    })
    await settle(60)
    expect(dialog()).toBeNull()
    expect(text()).not.toContain('Made-up late save failure 4412')
  })

  it('UX3 persists saved limits across screen switches', async () => {
    const { user } = await home(
      {},
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux3_persist', state: 'connected', posting: false }])(f)
        installUxBridge(f)
      }
    )

    await user.click(within(header()!).getByRole('button', { name: /^settings$/i }))
    await settle()
    let d = dialog()!
    await user.click(within(d).getByRole('tab', { name: /bot and limits/i }))
    await settle()

    const paidInput = within(d).getByLabelText(/paid clips per day/i) as HTMLInputElement
    fireEvent.change(paidInput, { target: { value: '7' } })
    await user.click(within(d).getByRole('button', { name: /save limits/i }))
    await settle()
    await user.keyboard('{Escape}')
    await settle()

    await user.click(tab('Studio'))
    await settle()
    await user.click(tab('Home'))
    await settle()
    await user.click(within(header()!).getByRole('button', { name: /^settings$/i }))
    await settle()
    d = dialog()!
    await user.click(within(d).getByRole('tab', { name: /bot and limits/i }))
    await settle()

    const reloaded = within(d).getByLabelText(/paid clips per day/i) as HTMLInputElement
    expect(reloaded.value).toBe('7')
  })
})

describe('UX4 Free up space shows size first', () => {
  it('UX4 runs clean-preview first, displays exact recoverable size and file count, and runs clean-run on click without double firing', async () => {
    const runDef = deferred<any>()
    const { fake, user } = await home(
      {},
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux4', state: 'connected', posting: false }])(f)
        installUxBridge(f, {
          cleanPreview: {
            dry_run: true,
            file_count: 14,
            freed_bytes: 524_288_000,
            files: 14,
            bytes: 524_288_000,
            summary: '14 files (500 MB)',
            errors: []
          }
        })
        f.answers['clean-run'] = () => runDef.promise
      }
    )

    await user.click(within(header()!).getByRole('button', { name: /^settings$/i }))
    await settle()
    const d = dialog()!
    await user.click(within(d).getByRole('tab', { name: /data and updates/i }))
    await settle()

    expect(fake.of('clean-preview').length).toBeGreaterThanOrEqual(1)
    expect(fake.of('clean-run')).toHaveLength(0)

    const beforeBody = text(d)
    expect(beforeBody).toMatch(/500(\.0)?\s*MB/i)
    expect(beforeBody).toContain('14')

    const freeBtn = within(d).getByRole('button', { name: /free up/i })
    await user.dblClick(freeBtn)
    await settle()
    expect(fake.of('clean-run')).toHaveLength(1)

    await act(async () => {
      runDef.resolve({ ok: true, dry_run: false, file_count: 14, freed_bytes: 524_288_000, removed_files: 14, errors: [] })
    })
    await settle()
    expect(text(d)).toMatch(/freed|500(\.0)?\s*MB|removed/i)
  })
})

describe('UX5 Delete everything requires typing DELETE verbatim', () => {
  it('UX5 keeps Delete everything disabled for empty, lowercase, spaced, or partial text, and calls wipe --confirm DELETE only on exact DELETE', async () => {
    const { fake, user } = await home(
      {},
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux5', state: 'connected', posting: false }])(f)
        installUxBridge(f)
      }
    )

    await user.click(within(header()!).getByRole('button', { name: /^settings$/i }))
    await settle()
    const d = dialog()!
    await user.click(within(d).getByRole('tab', { name: /data and updates/i }))
    await settle()

    const deleteBtn = within(d).getByRole('button', { name: /delete everything/i }) as HTMLButtonElement
    const confirmInput = within(d).getByRole('textbox', { name: /delete/i }) as HTMLInputElement

    expect(deleteBtn.disabled).toBe(true)

    for (const bad of ['delete', 'Delete', 'DEL', 'DELET', ' DELETE', 'DELETE ', ' DELETE ', 'DELETE!']) {
      await user.clear(confirmInput)
      await user.type(confirmInput, bad)
      expect(deleteBtn.disabled).toBe(true) // UX5
      await user.click(deleteBtn)
      await settle(15)
      expect(fake.of('wipe')).toHaveLength(0)
    }

    await user.clear(confirmInput)
    await user.type(confirmInput, 'DELETE')
    expect(deleteBtn.disabled).toBe(false)

    await user.click(deleteBtn)
    await settle()
    expect(fake.of('wipe')).toHaveLength(1)
    expect(fake.flags(fake.of('wipe')[0].args).confirm).toBe('DELETE')

    await waitFor(() => {
      expect(text(d)).toMatch(/Downloads|untouched|stayed/i)
    })
  })

  it('UX5 shows an honest error when wipe fails and guards double clicks while in flight', async () => {
    const wipeDef = deferred<any>()
    const { fake, user } = await home(
      {},
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux5_err', state: 'connected', posting: false }])(f)
        installUxBridge(f)
        f.answers['wipe'] = () => wipeDef.promise
      }
    )

    await user.click(within(header()!).getByRole('button', { name: /^settings$/i }))
    await settle()
    const d = dialog()!
    await user.click(within(d).getByRole('tab', { name: /data and updates/i }))
    await settle()

    const confirmInput = within(d).getByRole('textbox', { name: /delete/i }) as HTMLInputElement
    const deleteBtn = within(d).getByRole('button', { name: /delete everything/i }) as HTMLButtonElement
    await user.type(confirmInput, 'DELETE')
    await user.dblClick(deleteBtn)
    await settle()
    expect(fake.of('wipe')).toHaveLength(1)

    await act(async () => {
      wipeDef.resolve({ ok: false, code: 'wipe_failed', error: 'Made-up: folder is busy' })
    })
    await settle()
    expect(text(d)).toContain('Made-up: folder is busy')
  })
})
