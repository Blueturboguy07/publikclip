import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { isTauri } from '@tauri-apps/api/core'
import { listen } from '@tauri-apps/api/event'
import { api, bot } from '../api'
import { PAYOUT_SITE_LABELS, PAYOUT_SITE_SPECS } from './payouts'
import { openLink } from './source'
import type { PayoutSite } from './payouts'
import type {
  MarketplaceCampaignsResult,
  MarketplaceConnection,
  MarketplaceEarningsResult,
  ResearchAvailability,
  ResearchList
} from '../types'

export type Part = 'campaigns' | 'research' | 'earnings'
type Answer = { ok?: boolean; message?: string; error?: string }

export const problemText = (r: Answer | null | undefined, fallback: string) => r?.message || r?.error || fallback

/** The marketplace side of this app itself (the autoclip add-on): sign-ins, campaigns, suggestions, submissions. */
export function useMarket() {
  const [availability, setAvailability] = useState<ResearchAvailability | null>(null)
  const [connections, setConnections] = useState<MarketplaceConnection[]>([])
  const [campaigns, setCampaigns] = useState<MarketplaceCampaignsResult | null>(null)
  const [list, setList] = useState<ResearchList | null>(null)
  const [earnings, setEarnings] = useState<MarketplaceEarningsResult | null>(null)
  const [connecting, setConnecting] = useState<string | null>(null)
  const [linking, setLinking] = useState<string | null>(null)
  const [claiming, setClaiming] = useState<string | null>(null)
  const [linkChecks, setLinkChecks] = useState(0)
  const [payoutChecks, setPayoutChecks] = useState(0)
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  /** parts whose first read is over, good or not */
  const [loaded, setLoaded] = useState<Partial<Record<Part, boolean>>>({})
  const status = useRef<Promise<ResearchAvailability> | null>(null)
  /** how many sign-ins have loaded campaigns by themselves (UX85) */
  const [scans, setScans] = useState(0)
  const scanAfterSignIn = useRef<(name: string) => Promise<void>>(async () => {})

  const readConnections = useCallback(async () => {
    try {
      const r = await api.connections()
      if (r.ok === false) setError(problemText(r, 'Could not read the marketplace logins.'))
      else setConnections(r.connections ?? [])
    } catch (err) {
      setError(String(err))
    }
  }, [])

  const readCampaigns = useCallback(async () => {
    try {
      const r = await api.marketplaceCampaigns()
      if (r.ok !== false) setCampaigns(r)
    } catch {
      // nothing scouted yet
    }
  }, [])

  const readList = useCallback(async () => {
    try {
      const r = await api.researchList()
      if (r.ok === false) setError(problemText(r, 'Could not read the saved suggestions.'))
      else setList(r)
    } catch (err) {
      setError(String(err))
    }
  }, [])

  const readEarnings = useCallback(async () => {
    try {
      const r = await api.marketplaceEarnings()
      if (r.ok !== false) setEarnings(r)
    } catch {
      // nothing submitted yet
    }
  }, [])

  /** Saved local state only, no network. Called by a screen when it opens. */
  const load = useCallback(
    async (...parts: Part[]) => {
      setError(null)
      setNotice(null)
      status.current ??= api.researchStatus().catch((err) => ({ available: false, reason: String(err), home: '' }))
      const a = await status.current
      setAvailability(a)
      if (!a.available) {
        status.current = null
        return
      }
      const reads = { campaigns: readCampaigns, research: readList, earnings: readEarnings }
      await Promise.all([readConnections(), ...parts.map((p) => reads[p]())])
      setLoaded((cur) => ({ ...cur, ...Object.fromEntries(parts.map((p) => [p, true])) }))
    },
    [readConnections, readCampaigns, readList, readEarnings]
  )

  useEffect(() => {
    if (!isTauri()) return
    let off: (() => void) | null = null
    let disposed = false
    listen<{ marketplace: string; status: string; accounts?: boolean; payouts?: boolean; synced?: boolean }>('connection-event', ({ payload }) => {
      setConnecting((cur) => (cur === payload.marketplace ? null : cur))
      setLinking((cur) => (cur === payload.marketplace ? null : cur))
      setClaiming((cur) => (cur === payload.marketplace ? null : cur))
      if (payload.payouts) {
        void readEarnings()
        setPayoutChecks((n) => n + 1)
        if (payload.status === 'error' || payload.status === 'busy') {
          setError(payload.status === 'busy' ? 'That marketplace window is already open.' : 'Could not open that payout page.')
        } else {
          setNotice(payload.synced ? 'Payout balances updated.' : 'Payout window closed.')
        }
        return
      }
      void readConnections()
      setLinkChecks((n) => n + 1)
      if (payload.accounts) {
        void readCampaigns()
      } else if (payload.status === 'connected' || payload.status === 'unverified') {
        void scanAfterSignIn.current(payload.marketplace)
      }
    }).then((un) => {
      if (disposed) un()
      else off = un
    })
    return () => {
      disposed = true
      off?.()
    }
  }, [readConnections, readEarnings, readCampaigns])

  useEffect(() => {
    if (!connecting && !linking) return
    const timer = window.setInterval(readConnections, 4000)
    return () => window.clearInterval(timer)
  }, [connecting, linking, readConnections])

  const actSeq = useRef(0)
  /** Runs one action: one busy mark, one place for what went wrong. */
  const act = useCallback(async <T extends Answer>(id: string, fallback: string, fn: () => Promise<T>): Promise<T | null> => {
    setError(null)
    setNotice(null)
    const mine = ++actSeq.current
    setBusy(id)
    try {
      const r = await fn()
      if (r.ok === false) {
        setError(problemText(r, fallback))
        return null
      }
      return r
    } catch (err) {
      setError(String(err))
      return null
    } finally {
      if (actSeq.current === mine) setBusy(null) // a newer action still runs
    }
  }, [])

  /** UX85: a finished sign-in loads that platform's campaigns by itself. */
  scanAfterSignIn.current = async (name: string) => {
    const r = await act('scout', 'Signed in, but campaigns could not be loaded. Click Refresh campaigns.', () => api.marketplaceScout(name))
    if (!r) return
    await readCampaigns()
    setScans((n) => n + 1)
  }

  const connect = useCallback(async (name: string) => {
    setError(null)
    if (name === 'clipping') {
      openLink(PAYOUT_SITE_SPECS.clipping.url)
      return
    }
    setConnecting(name)
    try {
      await api.connectMarketplace(name)
    } catch (err) {
      setConnecting(null)
      setError(String(err))
    }
  }, [])

  const linkAccount = useCallback(async (name: string) => {
    setError(null)
    setLinking(name)
    try {
      await api.connectMarketplace(name, true)
    } catch (err) {
      setLinking(null)
      setError(String(err))
    }
  }, [])

  const openPayouts = useCallback(async (name: string) => {
    setError(null)
    setNotice(null)
    if (name === 'clipping') {
      openLink(PAYOUT_SITE_SPECS.clipping.url)
      return
    }
    if (!isTauri()) {
      setNotice('Opens this site payout page in the signed-in bot profile inside the desktop app.')
      return
    }
    setClaiming(name)
    try {
      await api.openPayouts(name)
    } catch (err) {
      setClaiming(null)
      setError(String(err))
    }
  }, [])

  const confirmSelf = useCallback(
    async (name: string, confirmed: boolean) => {
      await act(`self:${name}`, 'Could not save connection status.', () => bot.connectionSelfConfirm(name, confirmed))
      await readConnections()
    },
    [act, readConnections]
  )

  const check = useCallback(
    async (name: string) => {
      const r = await act(`check:${name}`, 'Could not check the login.', () => api.connections(name, true))
      if (r) {
        setConnections(r.connections ?? [])
        setLinkChecks((n) => n + 1)
      }
    },
    [act]
  )

  const disconnect = useCallback(
    async (name: string) => {
      await act(`off:${name}`, 'Could not disconnect.', () => api.disconnect(name))
      await Promise.all([readConnections(), readList(), readCampaigns()])
    },
    [act, readConnections, readList, readCampaigns]
  )

  const sync = useCallback(async () => {
    const r = await act('sync', 'Marketplace sync failed.', () => api.marketplaceSync())
    if (!r) return
    if (r.earnings) setEarnings(r.earnings)
    else await readEarnings()
    const failed = Object.entries(r.sync_results ?? {})
      .filter(([site, v]) => {
        const res = v as { ok?: unknown; reason?: unknown; skipped?: unknown } | null
        if (res?.ok !== false) return false
        // A site that was never connected is not a failure.
        const signedOut = res.reason === 'needs_login' || res.skipped === 'no_profile'
        return !signedOut || connections.some((c) => c.marketplace === site && c.status !== 'not_connected')
      })
      .map(([site]) => PAYOUT_SITE_LABELS[site as PayoutSite] ?? site)
    if (failed.length > 0) {
      setNotice(null)
      setError(`Could not sync ${failed.join(' and ')}. Showing the last numbers read.`)
      return
    }
    setNotice('Approvals, views and earnings are up to date.')
  }, [act, readEarnings, connections])

  const connected = useMemo(
    () => new Set(connections.filter((c) => c.status === 'connected' || c.status === 'unverified').map((c) => c.marketplace)),
    [connections]
  )

  return {
    availability, connections, connected, campaigns, list, earnings, connecting, linking, claiming, linkChecks, payoutChecks, busy, error, notice, loaded, scans,
    setError, setNotice, load, act, connect, linkAccount, openPayouts, confirmSelf, check, disconnect, sync, readCampaigns, readList, readEarnings
  }
}
export type Market = ReturnType<typeof useMarket>
