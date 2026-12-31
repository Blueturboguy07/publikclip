import { useEffect, useState } from 'react'
import { isTauri } from '@tauri-apps/api/core'
import { bot } from '../api'
import { openUrl } from '@tauri-apps/plugin-opener'
import type { AppealMode } from '../desk/appeals'
import type { DeskFeed } from '../desk/useDesk'
import { Btn, Sheet } from '../desk/ui'
import { opened } from '../report'
import type { AdlabelStatusSuccess, CleanPreviewSuccess, LimitsConfig } from '../accounts/bridge'
import { saveAppealsSettings, useAppeals } from '../accounts/useAppeals'
import {
  deleteEverything,
  fixAdlabels,
  getAdlabelStatus,
  getLimits,
  previewClean,
  runClean,
  saveLimits
} from '../accounts/useBotApp'
import { AiKeysPanel } from './AiKeysPanel'
import {
  checkAppUpdateNow,
  closeSettings,
  openChatSetup,
  openSettings,
  useAppUpdate,
  useSettingsState
} from './settingsStore'
import type { SettingsTab } from './settingsStore'
import './ux-a.css'

export { closeSettings, openSettings }
export type { SettingsTab }

const TABS: [SettingsTab, string][] = [
  ['ai', 'AI and keys'],
  ['limits', 'Bot and limits'],
  ['appeals', 'Appeals'],
  ['data', 'Data and updates']
]

const APP_VERSION_FALLBACK = '0.3.0'

function fmtBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(0)} MB`
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`
}

/** The first number outside what the bot takes, in one line; null when all fit (UX3). */
function outOfRange(l: LimitsConfig): string | null {
  const checks: [keyof LimitsConfig['ranges'], string][] = [
    ['posting_start_hour', 'Posting start'],
    ['posting_end_hour', 'Posting end'],
    ['paid_per_day', 'Paid clips per day'],
    ['min_gap_minutes', 'Minimum gap'],
    ['disk_cap_gb', 'Disk cap']
  ]
  for (const [key, label] of checks) {
    const { min, max } = l.ranges[key]
    const v = l[key]
    if (!Number.isFinite(v) || v < min || v > max) return `${label} must be between ${min} and ${max}.`
  }
  return null
}

function LimitsTab() {
  const [limits, setLimits] = useState<LimitsConfig | null>(null)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [okMsg, setOkMsg] = useState<string | null>(null)
  const [topicsInput, setTopicsInput] = useState('')
  const [topicsBusy, setTopicsBusy] = useState(false)
  const [topicsMsg, setTopicsMsg] = useState<string | null>(null)
  const [topicsErr, setTopicsErr] = useState<string | null>(null)

  const [adStatus, setAdStatus] = useState<AdlabelStatusSuccess | null>(null)
  const [adBusy, setAdBusy] = useState(false)
  const [adMsg, setAdMsg] = useState<string | null>(null)

  useEffect(() => {
    let alive = true
    setLoading(true)
    void Promise.all([getLimits(), getAdlabelStatus()]).then(([limRes, adRes]) => {
      if (!alive) return
      if (limRes.ok) setLimits(limRes.limits)
      else setErr(limRes.error)
      if (adRes.ok) setAdStatus(adRes)
      setLoading(false)
    })
    if (isTauri()) {
      void bot.setupState().then((res) => {
        if (!alive || !res.ok) return
        const list = res.topics?.preferred ?? []
        if (list.length > 0) setTopicsInput(list.join(', '))
      }).catch(() => undefined)
    }
    return () => {
      alive = false
    }
  }, [])

  const onSave = async () => {
    if (!limits || saving) return
    if (limits.posting_start_hour === limits.posting_end_hour) {
      setErr('Posting start and end hour must be different.')
      return
    }
    const bad = outOfRange(limits)
    if (bad) {
      setOkMsg(null)
      setErr(bad)
      return
    }
    setSaving(true)
    setErr(null)
    setOkMsg(null)
    const res = await saveLimits({
      posting_start_hour: limits.posting_start_hour,
      posting_end_hour: limits.posting_end_hour,
      paid_per_day: limits.paid_per_day,
      min_gap_minutes: limits.min_gap_minutes,
      disk_cap_gb: limits.disk_cap_gb,
      hold_new_clips: limits.hold_new_clips
    })
    setSaving(false)
    if (!res.ok) {
      setErr(res.error)
      return
    }
    setLimits(res.limits)
    setOkMsg('Limits saved.')
  }

  const onSaveTopics = async () => {
    setTopicsBusy(true)
    setTopicsErr(null)
    setTopicsMsg(null)
    const res = await bot.topicsSet(topicsInput.trim())
    setTopicsBusy(false)
    if (!res.ok) {
      setTopicsErr(res.error)
      return
    }
    setTopicsInput((res.topics?.preferred ?? []).join(', '))
    setTopicsMsg('Topics saved.')
  }

  const onFixLabels = async () => {
    if (adBusy) return
    setAdBusy(true)
    setAdMsg(null)
    const res = await fixAdlabels()
    setAdBusy(false)
    if (!res.ok) {
      setAdMsg(res.error)
      return
    }
    setAdMsg('Backfill started in background.')
    const next = await getAdlabelStatus()
    if (next.ok) setAdStatus(next)
  }

  return (
    <>
      <div className="ux-settings-section">
        <h3>Bot limits</h3>
        {loading && <p className="ux-settings-note">Loading limits...</p>}
        {limits && (
          <>
            <div className="ux-form-grid">
              <div className="ux-field">
                <label htmlFor="ux-start-hour">Posting starts (hour)</label>
                <input
                  id="ux-start-hour"
                  type="number"
                  min={limits.ranges.posting_start_hour.min}
                  max={limits.ranges.posting_start_hour.max}
                  value={limits.posting_start_hour}
                  onChange={(e) => setLimits({ ...limits, posting_start_hour: Number(e.target.value) })}
                />
                <small>
                  Range: {limits.ranges.posting_start_hour.min} to {limits.ranges.posting_start_hour.max}
                </small>
              </div>
              <div className="ux-field">
                <label htmlFor="ux-end-hour">Posting ends (hour)</label>
                <input
                  id="ux-end-hour"
                  type="number"
                  min={limits.ranges.posting_end_hour.min}
                  max={limits.ranges.posting_end_hour.max}
                  value={limits.posting_end_hour}
                  onChange={(e) => setLimits({ ...limits, posting_end_hour: Number(e.target.value) })}
                />
                <small>
                  Range: {limits.ranges.posting_end_hour.min} to {limits.ranges.posting_end_hour.max}
                </small>
              </div>
              <div className="ux-field">
                <label htmlFor="ux-paid-day">Paid clips per day</label>
                <input
                  id="ux-paid-day"
                  type="number"
                  min={limits.ranges.paid_per_day.min}
                  max={limits.ranges.paid_per_day.max}
                  value={limits.paid_per_day}
                  onChange={(e) => setLimits({ ...limits, paid_per_day: Number(e.target.value) })}
                />
                <small>
                  Range: {limits.ranges.paid_per_day.min} to {limits.ranges.paid_per_day.max}
                </small>
              </div>
              <div className="ux-field">
                <label htmlFor="ux-min-gap">Minimum gap (minutes)</label>
                <input
                  id="ux-min-gap"
                  type="number"
                  min={limits.ranges.min_gap_minutes.min}
                  max={limits.ranges.min_gap_minutes.max}
                  value={limits.min_gap_minutes}
                  onChange={(e) => setLimits({ ...limits, min_gap_minutes: Number(e.target.value) })}
                />
                <small>
                  Range: {limits.ranges.min_gap_minutes.min} to {limits.ranges.min_gap_minutes.max}
                </small>
              </div>
              <div className="ux-field">
                <label htmlFor="ux-disk-cap">Disk cap (GB)</label>
                <input
                  id="ux-disk-cap"
                  type="number"
                  min={limits.ranges.disk_cap_gb.min}
                  max={limits.ranges.disk_cap_gb.max}
                  value={limits.disk_cap_gb}
                  onChange={(e) => setLimits({ ...limits, disk_cap_gb: Number(e.target.value) })}
                />
                <small>
                  Range: {limits.ranges.disk_cap_gb.min} to {limits.ranges.disk_cap_gb.max}
                </small>
              </div>
            </div>
            <label className="ux-check-row">
              <input
                type="checkbox"
                checked={limits.hold_new_clips}
                onChange={(e) => setLimits({ ...limits, hold_new_clips: e.target.checked })}
              />
              Hold new clips for review before posting
            </label>
            <div className="dk-acts">
              <Btn icon="check" main disabled={saving} onClick={() => void onSave()}>
                {saving ? 'Saving...' : 'Save limits'}
              </Btn>
            </div>
          </>
        )}
        {err && (
          <p className="ux-settings-err" role="alert">
            {err}
          </p>
        )}
        {okMsg && <p className="ux-settings-ok">{okMsg}</p>}
      </div>

      <div className="ux-settings-section" data-testid="settings-topics-section">
        <h3>Clip topics</h3>
        <p className="ux-settings-note">Comma-separated topics the bot prefers when picking campaigns and clips.</p>
        <div className="ux-topics-row">
          <input
            aria-label="Clip topics"
            type="text"
            placeholder="gaming, podcasts, sports"
            value={topicsInput}
            onChange={(e) => setTopicsInput(e.target.value)}
          />
          <Btn icon="check" disabled={topicsBusy} onClick={() => void onSaveTopics()}>
            {topicsBusy ? 'Saving...' : 'Save topics'}
          </Btn>
        </div>
        {topicsErr && <p className="ux-settings-err" role="alert">{topicsErr}</p>}
        {topicsMsg && <p className="ux-settings-ok">{topicsMsg}</p>}
      </div>

      <div className="ux-settings-section">
        <h3>Paid disclosure labels (#ad)</h3>
        {adStatus ? (
          <>
            <div className="ux-stat-row">
              <span>
                Labeled: <strong>{adStatus.with_label}</strong>
              </span>
              <span>
                Missing: <strong>{adStatus.without_label}</strong>
              </span>
              <span>
                Unknown: <strong>{adStatus.unknown}</strong>
              </span>
            </div>
            {adStatus.without_label > 0 && (
              <div className="dk-acts">
                <Btn icon="check" disabled={adBusy} onClick={() => void onFixLabels()}>
                  {adBusy ? 'Fixing...' : `Fix ${adStatus.without_label} missing`}
                </Btn>
              </div>
            )}
          </>
        ) : (
          <p className="ux-settings-note">Ad-label counts appear once the local bot is ready.</p>
        )}
        {adMsg && <p className="ux-settings-note">{adMsg}</p>}
      </div>
    </>
  )
}

function AppealsTab({ feed }: { feed?: DeskFeed }) {
  const appeals = useAppeals(feed)
  const current = appeals.data?.settings
  const readOnly = feed?.source === 'published' && !appeals.localReady
  const [mode, setMode] = useState<AppealMode>(current?.mode ?? 'ask')
  const [about, setAbout] = useState(current?.about ?? '')
  const [saving, setSaving] = useState(false)
  const [msg, setMsg] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)

  useEffect(() => {
    if (!current) return
    setMode(current.mode)
    setAbout(current.about)
  }, [current?.mode, current?.about])

  const onSave = async () => {
    if (saving || readOnly) return
    setSaving(true)
    setMsg(null)
    setErr(null)
    const res = await saveAppealsSettings({ mode, about: about.trim() })
    setSaving(false)
    if (!res.ok) {
      setErr(res.error)
      return
    }
    setMsg('Appeal settings saved.')
  }

  return (
    <div className="ux-settings-section">
      <h3>Appeal defaults</h3>
      {readOnly && <p className="ux-settings-note">Read-only here. Change appeal settings on the bot computer.</p>}
      <div className="ux-engine-row" role="group" aria-label="Appeal mode">
        {(
          [
            ['ask', 'Ask before sending'],
            ['auto', 'Auto-send strong'],
            ['off', 'Off']
          ] as [AppealMode, string][]
        ).map(([id, label]) => (
          <button
            key={id}
            type="button"
            className="ux-engine-pill"
            aria-pressed={mode === id}
            disabled={readOnly || saving}
            onClick={() => setMode(id)}
          >
            {label}
          </button>
        ))}
      </div>
      <p className="ux-settings-note">Auto-sends strong appeals after your first. Weak ones still ask.</p>
      <div className="ux-field">
        <label htmlFor="ux-appeals-about">How you edit (optional)</label>
        <textarea
          id="ux-appeals-about"
          maxLength={240}
          disabled={readOnly || saving}
          value={about}
          placeholder="Optional: added to appeals to explain how you edit."
          onChange={(e) => setAbout(e.target.value.replace(/[\r\n]+/g, ' '))}
        />
        <small>{about.length}/240 characters</small>
      </div>
      {!readOnly && (
        <div className="dk-acts">
          <Btn icon="check" main disabled={saving} onClick={() => void onSave()}>
            {saving ? 'Saving...' : 'Save appeal settings'}
          </Btn>
        </div>
      )}
      {err && (
        <p className="ux-settings-err" role="alert">
          {err}
        </p>
      )}
      {msg && <p className="ux-settings-ok">{msg}</p>}
    </div>
  )
}

function DataUpdatesTab() {
  const update = useAppUpdate()
  const [clean, setClean] = useState<CleanPreviewSuccess | null>(null)
  const [cleanLoading, setCleanLoading] = useState(true)
  const [cleanBusy, setCleanBusy] = useState(false)
  const [cleanMsg, setCleanMsg] = useState<string | null>(null)

  const [confirmDelete, setConfirmDelete] = useState('')
  const [deleteBusy, setDeleteBusy] = useState(false)
  const [deleteMsg, setDeleteMsg] = useState<string | null>(null)
  const [deleteErr, setDeleteErr] = useState<string | null>(null)

  const loadClean = async () => {
    setCleanLoading(true)
    const res = await previewClean()
    setCleanLoading(false)
    if (res.ok) setClean(res)
    else setCleanMsg(res.error)
  }

  useEffect(() => {
    void loadClean()
  }, [])

  const onClean = async () => {
    if (cleanBusy) return
    setCleanBusy(true)
    setCleanMsg(null)
    const res = await runClean()
    setCleanBusy(false)
    if (!res.ok) {
      setCleanMsg(res.error)
      return
    }
    setCleanMsg(`Freed ${fmtBytes(res.freed_bytes)} (${res.removed_files} files).`)
    await loadClean()
  }

  const onDeleteAll = async () => {
    if (confirmDelete !== 'DELETE' || deleteBusy) return
    setDeleteBusy(true)
    setDeleteErr(null)
    setDeleteMsg(null)
    const res = await deleteEverything(confirmDelete)
    setDeleteBusy(false)
    if (!res.ok) {
      setDeleteErr(res.error)
      return
    }
    setConfirmDelete('')
    const stayed = Array.isArray(res.stayed)
      ? res.stayed.join(', ')
      : typeof res.stayed === 'string'
        ? res.stayed
        : ''
    setDeleteMsg(stayed ? `Deleted local app data. Left in place: ${stayed}.` : 'Local app data deleted.')
  }

  const version = update.notice?.current ?? APP_VERSION_FALLBACK

  return (
    <>
      <div className="ux-settings-section">
        <h3>Free up space</h3>
        {cleanLoading ? (
          <p className="ux-settings-note">Checking temporary files...</p>
        ) : clean ? (
          <p className="ux-settings-note">
            Can free <strong>{fmtBytes(clean.bytes)}</strong> ({clean.summary}).
          </p>
        ) : (
          <p className="ux-settings-note">Could not calculate temporary files.</p>
        )}
        <div className="dk-acts">
          <Btn
            icon="check"
            main
            disabled={cleanLoading || cleanBusy || !clean || clean.bytes === 0}
            onClick={() => void onClean()}
          >
            {cleanBusy ? 'Cleaning...' : clean ? `Free up ${fmtBytes(clean.bytes)}` : 'Free up space'}
          </Btn>
          <Btn icon="refresh" disabled={cleanLoading || cleanBusy} onClick={() => void loadClean()}>
            Recheck
          </Btn>
        </div>
        {cleanMsg && <p className="ux-settings-ok">{cleanMsg}</p>}
      </div>

      <div className="ux-settings-section">
        <h3>Version and updates</h3>
        <p className="ux-settings-note">
          Version <strong className="mono">{version}</strong>
          {update.notice?.update_available && update.notice.latest
            ? ` · Update available: ${update.notice.latest}`
            : update.checkedAt
              ? ' · Up to date'
              : ''}
        </p>
        <div className="dk-acts">
          <Btn icon="refresh" disabled={update.checking} onClick={() => void checkAppUpdateNow(true)}>
            {update.checking ? 'Checking...' : 'Check for updates'}
          </Btn>
          {update.notice?.update_available && update.notice.url && (
            <Btn
              icon="open"
              main
              onClick={() => {
                const url = update.notice?.url
                if (!url) return
                if (isTauri()) void openUrl(url)
                else window.open(url, '_blank', 'noopener,noreferrer')
              }}
            >
              Download update
            </Btn>
          )}
        </div>
        {update.error && (
          <p className="ux-settings-err" role="alert">
            {update.error}
          </p>
        )}
      </div>

      <div className="ux-settings-section ux-danger">
        <h3>Delete everything</h3>
        <p className="ux-settings-note">
          Removes all local bot data, saved sessions, and settings. Type <strong>DELETE</strong> to confirm.
        </p>
        <div className="ux-danger-row">
          <input
            type="text"
            aria-label="Type DELETE to confirm"
            placeholder="Type DELETE"
            value={confirmDelete}
            onChange={(e) => setConfirmDelete(e.target.value)}
          />
          <Btn
            icon="close"
            className="ux-btn-danger"
            disabled={confirmDelete !== 'DELETE' || deleteBusy}
            onClick={() => void onDeleteAll()}
          >
            {deleteBusy ? 'Deleting...' : 'Delete everything'}
          </Btn>
        </div>
        {deleteErr && (
          <p className="ux-settings-err" role="alert">
            {deleteErr}
          </p>
        )}
        {deleteMsg && <p className="ux-settings-ok">{deleteMsg}</p>}
      </div>
    </>
  )
}

export function SettingsSheet({
  open,
  initialTab = 'ai',
  feed,
  onClose
}: {
  open: boolean
  initialTab?: SettingsTab
  feed?: DeskFeed
  onClose: () => void
}) {
  const [tab, setTab] = useState<SettingsTab>(initialTab)

  useEffect(() => {
    if (!open) return
    setTab(initialTab)
    opened('settings')
  }, [open, initialTab])

  if (!open) return null

  return (
    <Sheet title="Settings" wide="wide" onClose={onClose}>
      {(close) => (
        <>
          <div className="dk-dialog-head">
            <h2>Settings</h2>
            <div className="ux-settings-head-acts">
              <Btn
                icon="send"
                onClick={() => {
                  close()
                  openChatSetup()
                }}
              >
                Set up by chat
              </Btn>
              <Btn icon="close" onClick={close} aria-label="Close" />
            </div>
          </div>
          <div className="ux-settings-tabs" role="tablist" aria-label="Settings sections">
            {TABS.map(([id, label]) => (
              <button
                key={id}
                type="button"
                role="tab"
                className="ux-settings-tab"
                aria-selected={tab === id}
                onClick={() => setTab(id)}
              >
                {label}
              </button>
            ))}
          </div>
          <div className="ux-settings-body" role="tabpanel">
            {tab === 'ai' && <AiKeysPanel />}
            {tab === 'limits' && <LimitsTab />}
            {tab === 'appeals' && <AppealsTab feed={feed} />}
            {tab === 'data' && <DataUpdatesTab />}
          </div>
        </>
      )}
    </Sheet>
  )
}

/** Mounted once in App.tsx so `openSettings(tab)` works from every screen (UX1). */
export function SettingsSheetHost({ feed }: { feed?: DeskFeed }) {
  const { open, tab } = useSettingsState()
  return <SettingsSheet open={open} initialTab={tab} feed={feed} onClose={closeSettings} />
}
