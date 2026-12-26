import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { isTauri } from '@tauri-apps/api/core'
import { listen } from '@tauri-apps/api/event'
import { api } from '../api'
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
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  /** parts whose first read is over, good or not */
  const [loaded, setLoaded] = useState<Partial<Record<Part, boolean>>>({})
  const status = useRef<Promise<ResearchAvailability> | null>(null)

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
    listen<{ marketplace: string; status: string }>('connection-event', ({ payload }) => {
      setConnecting((cur) => (cur === payload.marketplace ? null : cur))
      readConnections()
    }).then((un) => {
      if (disposed) un()
      else off = un
    })
    return () => {
      disposed = true
      off?.()
    }
  }, [readConnections])

  useEffect(() => {
    if (!connecting) return
    const timer = window.setInterval(readConnections, 4000)
    return () => window.clearInterval(timer)
  }, [connecting, readConnections])

  /** Runs one action: one busy mark, one place for what went wrong. */
  const act = useCallback(async <T extends Answer>(id: string, fallback: string, fn: () => Promise<T>): Promise<T | null> => {
    setError(null)
    setNotice(null)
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
      setBusy(null)
    }
  }, [])

  const connect = useCallback(async (name: string) => {
    setError(null)
    setConnecting(name)
    try {
      await api.connectMarketplace(name)
    } catch (err) {
      setConnecting(null)
      setError(String(err))
    }
  }, [])

  const check = useCallback(
    async (name: string) => {
      const r = await act(`check:${name}`, 'Could not check the login.', () => api.connections(name))
      if (r) setConnections(r.connections ?? [])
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
    setNotice('Approvals, views and earnings are up to date.')
  }, [act, readEarnings])

  const connected = useMemo(
    () => new Set(connections.filter((c) => c.status === 'connected' || c.status === 'unverified').map((c) => c.marketplace)),
    [connections]
  )

  return {
    availability, connections, connected, campaigns, list, earnings, connecting, busy, error, notice, loaded,
    setError, setNotice, load, act, connect, check, disconnect, sync, readCampaigns, readList, readEarnings
  }
}
export type Market = ReturnType<typeof useMarket>
