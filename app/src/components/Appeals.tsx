import { useEffect, useMemo, useRef, useState } from 'react'
import { bot } from '../api'
import {
  appealChangeText,
  appealClipLabel,
  appealDaysLeftWords,
  appealFileLabel,
  appealStateDisplay,
  appealVerdictWords,
  fmtFileSize,
  isWaitingForOwner
} from '../desk/appeals'
import type { AppealItem, AppealMode } from '../desk/appeals'
import { fmtDay } from '../desk/model'
import { openLink } from '../desk/source'
import { Btn, Icon, openSettings, platformName, Sheet, Shell } from '../desk/ui'
import type { Go } from '../desk/ui'
import type { DeskFeed } from '../desk/useDesk'
import {
  openAppealEvidenceFile,
  saveAppealsSettings,
  sendAppeal,
  skipAppeal,
  useAppeals
} from '../accounts/useAppeals'
import { isTauriRuntime } from '../editor/bridge'
import '../desk/ux-b.css'

/** Appeals: rejected clips, inline draft editing, one-click decisions, and appeal settings. */

interface Props {
  feed: DeskFeed
  go: Go
  /** optional submission_id to open immediately (from Home "Needs you" or Clips) */
  find: string | null
}

type View = 'list' | 'settings'
type Filter = 'all' | 'waiting' | 'sent' | 'closed'

const FILTERS: [Filter, string][] = [
  ['all', 'All'],
  ['waiting', 'Waits for you'],
  ['sent', 'Sent'],
  ['closed', 'Finished']
]

const APPEAL_MODES: { value: AppealMode; label: string; description: string }[] = [
  { value: 'auto', label: 'Automatic', description: 'Auto-sends strong appeals after your first. Weak ones still ask.' },
  { value: 'ask', label: 'Ask me first', description: 'Prepare appeals and wait for you to send them.' },
  { value: 'off', label: 'Off', description: 'Pause preparing and sending appeals.' }
]

const DEFAULT_DRAFT_MAX = 500

function AppealStatePill({ item }: { item: AppealItem }) {
  const disp = appealStateDisplay(item)
  return (
    <span className={`dk-ap-pill dk-ap-pill-${disp.tone}`}>
      <i aria-hidden="true" />
      {disp.label}
    </span>
  )
}

function SendConfirmDialog({
  clipLabel,
  busy,
  onConfirm,
  onClose
}: {
  clipLabel: string
  busy: boolean
  onConfirm: () => void
  onClose: () => void
}) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const box = ref.current
    if (!box || box.open) return
    box.showModal()
  }, [])

  return (
    <dialog
      ref={ref}
      className="dk-dialog dk-ap-confirm"
      role="alertdialog"
      aria-label="Send appeal confirmation"
      onClose={(e) => e.target === ref.current && onClose()}
      onClick={(e) => e.target === ref.current && !busy && ref.current?.close()}
    >
      <div className="dk-dialog-in">
        <div className="dk-dialog-body">
          <h2>Send appeal?</h2>
          <p className="dk-ap-confirm-warn">You can appeal a clip only once.</p>
          <p>
            Clip: <strong>{clipLabel}</strong>
          </p>
          <div className="dk-dialog-actions">
            <Btn icon="send" main disabled={busy} onClick={onConfirm}>
              {busy ? 'Sending...' : 'Send appeal'}
            </Btn>
            <Btn icon="close" disabled={busy} onClick={() => ref.current?.close()}>
              Cancel
            </Btn>
          </div>
        </div>
      </div>
    </dialog>
  )
}

function AppealDetailSheet({
  item,
  now,
  busy,
  startEditing = false,
  onChanged,
  onClose
}: {
  item: AppealItem
  now: number
  busy: string | null
  startEditing?: boolean
  onChanged: () => void
  onClose: () => void
}) {
  const [confirmOpen, setConfirmOpen] = useState(false)
  const [actionMsg, setActionMsg] = useState<{ ok: boolean; text: string } | null>(null)
  const [fileError, setFileError] = useState<string | null>(null)
  const [editing, setEditing] = useState(startEditing)
  const [draftText, setDraftText] = useState(item.draft || '')
  const [savedDraft, setSavedDraft] = useState(item.draft || '')
  /** AP37: the version on screen, and the one the owner is asked to confirm */
  const [revision, setRevision] = useState<number | null>(item.draft_revision ?? null)
  const [confirmRevision, setConfirmRevision] = useState<number | null>(null)
  const [savingDraft, setSavingDraft] = useState(false)
  const [copied, setCopied] = useState(false)

  useEffect(() => {
    setDraftText(item.draft || '')
    setSavedDraft(item.draft || '')
    setRevision(item.draft_revision ?? null)
  }, [item.submission_id, item.draft, item.draft_revision])

  const disp = appealStateDisplay(item)
  const clipLabel = appealClipLabel(item)
  const daysWords = appealDaysLeftWords(item, now)
  const change = appealChangeText(item)
  const verdict = isWaitingForOwner(item) ? appealVerdictWords(item.verdict) : null
  const files = item.files.slice(0, 5)
  const maxChars = item.draft_max_chars ?? DEFAULT_DRAFT_MAX
  const draftOver = draftText.length > maxChars
  const shownDraft = item.sent_draft ?? savedDraft
  const canEditDraft =
    !item.remote_only &&
    !item.already_tried &&
    item.state !== 'skipped' &&
    item.state !== 'expired' &&
    !item.deadline_passed
  const isBusy = busy === `send:${item.submission_id}` || busy === `skip:${item.submission_id}` || savingDraft

  async function handleSaveDraft() {
    const trimmed = draftText.trim()
    if (!trimmed) {
      setActionMsg({ ok: false, text: 'Appeal text cannot be empty.' })
      return
    }
    if (trimmed.length > maxChars) {
      setActionMsg({ ok: false, text: `Appeal text must be ${maxChars} characters or fewer.` })
      return
    }
    setSavingDraft(true)
    setActionMsg(null)
    try {
      if (!isTauriRuntime()) {
        setSavedDraft(trimmed)
        setDraftText(trimmed)
        setEditing(false)
        setActionMsg({ ok: true, text: 'Saved appeal draft.' })
        return
      }
      const res = await bot.appealDraftSet(item.submission_id, trimmed)
      if (res.ok) {
        setRevision(res.draft_revision ?? (typeof res.appeal?.draft_revision === 'number' ? res.appeal.draft_revision : null))
        setSavedDraft(trimmed)
        setDraftText(trimmed)
        setEditing(false)
        setActionMsg({ ok: true, text: 'Saved appeal draft.' })
        onChanged()
      } else {
        setActionMsg({ ok: false, text: res.error || 'Could not save appeal draft.' })
      }
    } catch {
      setActionMsg({ ok: false, text: 'Could not reach the posting bot.' })
    } finally {
      setSavingDraft(false)
    }
  }

  async function handleCopyDraft() {
    const toCopy = editing ? draftText : shownDraft
    if (!toCopy) return
    try {
      await navigator.clipboard.writeText(toCopy)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1800)
    } catch {
      setActionMsg({ ok: false, text: 'Could not copy text.' })
    }
  }

  async function handleConfirmSend() {
    setActionMsg(null)
    const res = await sendAppeal(item.submission_id, confirmRevision)
    setConfirmOpen(false)
    if (res.ok) {
      const nextDisp = appealStateDisplay(res.appeal)
      setActionMsg({ ok: true, text: `Appeal updated: ${nextDisp.label}.` })
      onChanged()
    } else {
      setActionMsg({ ok: false, text: res.error })
      onChanged()
    }
  }

  async function handleSkip() {
    setActionMsg(null)
    const res = await skipAppeal(item.submission_id)
    if (res.ok) {
      setActionMsg({ ok: true, text: 'Marked as do not appeal.' })
      onChanged()
    } else {
      setActionMsg({ ok: false, text: res.error })
      onChanged()
    }
  }

  async function handleOpenFile(path: string) {
    setFileError(null)
    const res = await openAppealEvidenceFile(path)
    if (!res.ok) {
      setFileError(res.error)
    }
  }

  return (
    <>
      <Sheet title={clipLabel} wide="wide" onClose={onClose}>
        {(close) => (
          <div className="dk-dialog-body dk-ap-sheet">
            <div className="dk-ap-sheet-head">
              <div>
                <h2>{clipLabel}</h2>
                <p className="dk-ap-meta">
                  {item.campaign_title ?? item.campaign_id ?? 'Unknown campaign'}
                  {item.platform ? ` · ${platformName(item.platform)}` : ''}
                  {` · ${daysWords}`}
                </p>
              </div>
              <AppealStatePill item={item} />
            </div>

            {disp.why && <p className="dk-ap-why">{disp.why}</p>}

            <section className="dk-ap-sec">
              <h3>Platform rejection reason</h3>
              <p className="dk-reason">{item.rejection_note ?? 'No reason given by the platform.'}</p>
            </section>

            {isWaitingForOwner(item) && (verdict || item.reasons.length > 0) && (
              <section className="dk-ap-sec">
                <h3>Should you appeal?</h3>
                {verdict && <p className="dk-ap-change">{verdict}</p>}
                {item.reasons.length > 0 && (
                  <ul className="dk-ap-reasons">
                    {item.reasons.map((reason, i) => <li key={i}>{reason}</li>)}
                  </ul>
                )}
              </section>
            )}

            {change && (
              <section className="dk-ap-sec">
                <h3>What the bot changed for later clips</h3>
                <p className="dk-ap-change">{change}</p>
              </section>
            )}

            <section className="dk-ap-sec">
              <div className="ux-draft-bar">
                <h3>{item.sent_draft ? 'Text sent' : 'Text to send'}</h3>
                <div className="dk-acts">
                  {(shownDraft || editing) && (
                    <button type="button" className="ux-mini-btn" onClick={() => void handleCopyDraft()}>
                      {copied ? 'Copied' : 'Copy text'}
                    </button>
                  )}
                  {canEditDraft && !editing && (
                    <button
                      type="button"
                      className="ux-mini-btn"
                      disabled={isBusy}
                      onClick={() => {
                        setDraftText(savedDraft)
                        setEditing(true)
                      }}
                    >
                      Edit draft
                    </button>
                  )}
                </div>
              </div>

              {item.send_block_reason && item.send_block_reason !== item.file_problem && (
                <p className="dk-ap-err">{item.send_block_reason}</p>
              )}

              {editing ? (
                <div className="ux-draft-edit">
                  <textarea
                    aria-label="Edit appeal text"
                    value={draftText}
                    disabled={savingDraft}
                    onChange={(e) => setDraftText(e.target.value)}
                  />
                  <div className="ux-draft-bar">
                    <span className={`ux-draft-count ${draftOver ? 'ux-draft-count-over' : ''}`}>
                      {draftText.length} / {maxChars} characters
                    </span>
                    <div className="dk-acts">
                      <button
                        type="button"
                        className="ux-mini-btn ux-mini-btn-main"
                        disabled={savingDraft || draftOver || !draftText.trim()}
                        onClick={() => void handleSaveDraft()}
                      >
                        {savingDraft ? 'Saving...' : 'Save draft'}
                      </button>
                      <button
                        type="button"
                        className="ux-mini-btn"
                        disabled={savingDraft}
                        onClick={() => {
                          setDraftText(savedDraft)
                          setEditing(false)
                        }}
                      >
                        Cancel
                      </button>
                    </div>
                  </div>
                </div>
              ) : shownDraft ? (
                <>
                  <small>
                    {shownDraft.length}{item.draft_max_chars != null && ` / ${item.draft_max_chars}`} characters
                  </small>
                  <pre className="dk-ap-draft" tabIndex={0} aria-label={item.sent_draft ? 'Appeal text sent' : 'Appeal text to send'}>
                    {shownDraft}
                  </pre>
                </>
              ) : item.state === 'pending_evidence' ? (
                <p className="dk-none">Draft is still being prepared.</p>
              ) : item.remote_only ? (
                <p className="dk-none">Full draft text is stored on the bot computer.</p>
              ) : (
                <p className="dk-none">No appeal text was prepared for this rejection.</p>
              )}
            </section>

            {item.file_problem && <p className="dk-ap-err">{item.file_problem}</p>}
            {files.length > 0 ? (
              <section className="dk-ap-sec">
                <h3>Files attached ({files.length})</h3>
                <ul className="dk-ap-files">
                  {files.map((file, i) => (
                    <li key={`${file.path}-${i}`}>
                      <button
                        type="button"
                        className="dk-ap-file-btn"
                        disabled={!file.exists || item.remote_only}
                        onClick={() => void handleOpenFile(file.path)}
                      >
                        <Icon name="open" />
                        <span className="dk-ap-file-name">
                          <strong>{appealFileLabel(file, i)}</strong>
                          <small>{file.name}</small>
                        </span>
                        {file.size_bytes > 0 && <span className="dk-ap-file-size">{fmtFileSize(file.size_bytes)}</span>}
                        {!file.exists && <small className="dk-ap-missing">File missing</small>}
                      </button>
                    </li>
                  ))}
                </ul>
                {fileError && (
                  <p className="dk-ap-err" role="alert">
                    {fileError}
                  </p>
                )}
              </section>
            ) : (
              <p className="dk-none">
                {item.remote_only ? 'Files are only shown on the bot computer.' : 'No attachments.'}
              </p>
            )}

            {(item.risks.length > 0 || item.missing.length > 0) && (
              <section className="dk-ap-sec dk-ap-risks">
                <h3>Risks and missing items</h3>
                <ul>
                  {item.risks.map((rk, idx) => (
                    <li key={`risk-${idx}`}>{rk}</li>
                  ))}
                  {item.missing.map((ms, idx) => (
                    <li key={`miss-${idx}`}>{ms}</li>
                  ))}
                </ul>
              </section>
            )}

            {(item.outcome || item.outcome_reason) && (
              <section className="dk-ap-sec">
                <h3>Outcome</h3>
                <p>
                  <strong>{item.outcome === 'won' ? 'Won' : item.outcome === 'lost' ? 'Lost' : item.outcome}</strong>
                  {item.outcome_reason ? `: ${item.outcome_reason}` : ''}
                </p>
              </section>
            )}

            {item.already_tried && (
              <p className="dk-ap-locked" role="status">
                Status: <strong>{disp.label}</strong>
                {item.sent_at
                  ? ` on ${fmtDay(item.sent_at)}`
                  : item.send_attempted_at
                    ? ` (tried ${fmtDay(item.send_attempted_at)})`
                    : ''}
                . Appeals can only be sent once.
              </p>
            )}

            {!item.already_tried && item.state === 'skipped' && (
              <p className="dk-ap-locked" role="status">
                Marked as do not appeal. The bot will not send this appeal.
              </p>
            )}

            {!item.already_tried && (item.state === 'expired' || item.deadline_passed) && (
              <p className="dk-ap-locked" role="status">
                The appeal deadline has passed.
              </p>
            )}

            {item.remote_only && !item.already_tried && (
              <p className="dk-ap-locked">
                Read-only here. Open PublikClip on the bot computer to act.
              </p>
            )}

            {actionMsg && (
              <p className={actionMsg.ok ? 'dk-ap-ok' : 'dk-ap-err'} role="status">
                {actionMsg.text}
              </p>
            )}

            <div className="dk-dialog-actions">
              {!item.remote_only && !item.already_tried && item.can_send && (
                <Btn
                  icon="send"
                  main
                  disabled={isBusy}
                  onClick={() => {
                    if (editing && draftText.trim() !== savedDraft.trim()) {
                      setActionMsg({ ok: false, text: 'Save your draft changes before sending.' })
                      return
                    }
                    setConfirmRevision(revision)
                    setConfirmOpen(true)
                  }}
                >
                  {busy === `send:${item.submission_id}` ? 'Sending...' : 'Send appeal'}
                </Btn>
              )}
              {!item.remote_only && !item.already_tried && item.can_skip && (
                <Btn icon="close" disabled={isBusy} onClick={() => void handleSkip()}>
                  {busy === `skip:${item.submission_id}` ? 'Saving...' : 'Do not appeal'}
                </Btn>
              )}
              {item.post_url && (
                <Btn icon="open" onClick={() => openLink(item.post_url!)}>
                  Open clip
                </Btn>
              )}
              <Btn icon="close" onClick={close}>
                Close
              </Btn>
            </div>
          </div>
        )}
      </Sheet>

      {confirmOpen && (
        <SendConfirmDialog
          clipLabel={clipLabel}
          busy={busy === `send:${item.submission_id}`}
          onConfirm={() => void handleConfirmSend()}
          onClose={() => setConfirmOpen(false)}
        />
      )}
    </>
  )
}

function AppealsSettingsPanel({
  mode,
  about,
  busy,
  remoteOnly,
  onSaved
}: {
  mode: AppealMode
  about: string
  busy: boolean
  remoteOnly: boolean
  onSaved: () => void
}) {
  const [aboutDraft, setAboutDraft] = useState(about)
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)

  useEffect(() => {
    setAboutDraft(about)
  }, [about])

  async function saveMode(nextMode: AppealMode) {
    setMsg(null)
    const res = await saveAppealsSettings({ mode: nextMode })
    if (res.ok) {
      setMsg({
        ok: true,
        text: 'Saved appeal mode.'
      })
      onSaved()
    } else {
      setMsg({ ok: false, text: res.error })
    }
  }

  async function saveAbout(e: React.FormEvent) {
    e.preventDefault()
    setMsg(null)
    const cleaned = aboutDraft.replace(/[\r\n]+/g, ' ').trim()
    if (cleaned.startsWith('-')) {
      setMsg({ ok: false, text: 'Do not start this line with a dash.' })
      return
    }
    const res = await saveAppealsSettings({ about: cleaned })
    if (res.ok) {
      setAboutDraft(res.settings.about)
      setMsg({ ok: true, text: cleaned ? 'Saved your line for future appeals.' : 'Cleared.' })
      onSaved()
    } else {
      setMsg({ ok: false, text: res.error })
    }
  }

  return (
    <section className="dk-ap-settings" aria-label="Appeal settings">
      <div className="ux-draft-bar">
        <span className="dk-ap-setting-note">Also available under Settings &gt; Appeals.</span>
        <Btn icon="settings" onClick={() => openSettings('appeals')}>
          Open Settings
        </Btn>
      </div>
      {remoteOnly && (
        <p className="dk-ap-locked">
          Read-only here. Change appeal settings on the bot computer.
        </p>
      )}

      <fieldset className="dk-ap-modes" disabled={busy || remoteOnly}>
        <legend className="dk-ap-setting-title">Appeal mode</legend>
        {APPEAL_MODES.map(({ value, label, description }) => (
          <label className="dk-ap-mode" key={value}>
            <input
              type="radio"
              name="appeals-mode"
              value={value}
              checked={mode === value}
              aria-describedby={`appeals-mode-${value}`}
              onChange={() => void saveMode(value)}
            />
            <span className="dk-ap-setting-copy">
              <span className="dk-ap-setting-title">{label}</span>
              <span id={`appeals-mode-${value}`} className="dk-ap-setting-note">{description}</span>
            </span>
          </label>
        ))}
      </fieldset>

      <form className="dk-ap-about-form" onSubmit={(e) => void saveAbout(e)}>
        <label htmlFor="appeals-about-input" className="dk-ap-setting-title">
          One line about yourself
        </label>
        <p className="dk-ap-setting-note">
          Optional: added to appeals to explain how you edit.
        </p>
        <div className="dk-ap-about-row">
          <input
            id="appeals-about-input"
            type="text"
            maxLength={240}
            value={aboutDraft}
            disabled={busy || remoteOnly}
            placeholder="My channel shares short clips from founder interviews."
            onChange={(e) => setAboutDraft(e.target.value.replace(/[\r\n]+/g, ' '))}
          />
          <Btn icon="check" main type="submit" disabled={busy || remoteOnly}>
            {busy ? 'Saving...' : 'Save'}
          </Btn>
        </div>
      </form>

      {msg && (
        <p className={msg.ok ? 'dk-ap-ok' : 'dk-ap-err'} role="status">
          {msg.text}
        </p>
      )}
    </section>
  )
}

export default function Appeals({ feed, go, find }: Props) {
  const { phase, data, localReady, busy, error, refresh } = useAppeals(feed)
  const [view, setView] = useState<View>('list')
  const [filter, setFilter] = useState<Filter>('all')
  const [openId, setOpenId] = useState<string | null>(find)
  const [openInEdit, setOpenInEdit] = useState(false)
  const [quickConfirm, setQuickConfirm] = useState<AppealItem | null>(null)
  const [listMsg, setListMsg] = useState<{ ok: boolean; text: string } | null>(null)

  useEffect(() => {
    if (find) {
      setView('list')
      setOpenId(find)
      setOpenInEdit(false)
    }
  }, [find])

  const items = data?.items ?? []
  const settings = data?.settings ?? { mode: 'ask' as AppealMode, about: '' }
  const remoteOnly = data?.source === 'remote' && !localReady

  const waitingCount = useMemo(() => items.filter(isWaitingForOwner).length, [items])
  const sentCount = useMemo(
    () => items.filter((a) => a.state === 'sending' || a.state === 'sent' || a.state === 'send_uncertain').length,
    [items]
  )
  const wonCount = useMemo(() => items.filter((a) => a.state === 'won').length, [items])
  const lostCount = useMemo(() => items.filter((a) => a.state === 'lost').length, [items])

  const shown = useMemo(() => {
    if (filter === 'waiting') return items.filter(isWaitingForOwner)
    if (filter === 'sent') {
      return items.filter((a) => a.state === 'sending' || a.state === 'sent' || a.state === 'send_uncertain')
    }
    if (filter === 'closed') {
      return items.filter((a) => ['won', 'lost', 'do_not_appeal', 'skipped', 'expired'].includes(a.state))
    }
    return items
  }, [items, filter])

  const openItem = useMemo(
    () => (openId ? items.find((a) => a.submission_id === openId || a.cr_submission_id === openId) ?? null : null),
    [items, openId]
  )

  const refreshAll = () => {
    void refresh()
    feed.read()
  }

  async function handleQuickSend(item: AppealItem) {
    setListMsg(null)
    const res = await sendAppeal(item.submission_id, item.draft_revision)
    setQuickConfirm(null)
    if (res.ok) {
      const nextDisp = appealStateDisplay(res.appeal)
      setListMsg({ ok: true, text: `Appeal updated: ${nextDisp.label}.` })
      refreshAll()
    } else {
      setListMsg({ ok: false, text: res.error })
      refreshAll()
    }
  }

  async function handleQuickSkip(item: AppealItem) {
    setListMsg(null)
    const res = await skipAppeal(item.submission_id)
    if (res.ok) {
      setListMsg({ ok: true, text: 'Marked as do not appeal.' })
      refreshAll()
    } else {
      setListMsg({ ok: false, text: res.error })
      refreshAll()
    }
  }

  return (
    <Shell here="appeals" go={go} feed={feed}>
      <main className="dk-main dk-ap-main">
        <div className="dk-ap-top">
          <div className="dk-seg" role="tablist" aria-label="Appeals views">
            <button
              type="button"
              role="tab"
              aria-selected={view === 'list'}
              onClick={() => setView('list')}
            >
              <Icon name="appeal" />
              Appeals{items.length > 0 ? ` (${items.length})` : ''}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={view === 'settings'}
              onClick={() => setView('settings')}
            >
              <Icon name="settings" />
              Settings
            </button>
          </div>

          <div className="dk-ap-summary">
            {data && (
              <span className="dk-ap-pill dk-ap-pill-info">
                <i aria-hidden="true" />
                Mode: {APPEAL_MODES.find((option) => option.value === settings.mode)?.label}
              </span>
            )}
            {items.length > 0 && (
              <>
                <span>Waits for you: {waitingCount}</span>
                <span>Sent: {sentCount}</span>
                {wonCount > 0 && <span>Won: {wonCount}</span>}
                {lostCount > 0 && <span>Lost: {lostCount}</span>}
              </>
            )}
          </div>
        </div>

        {error && !data && (
          <div className="dk-problem dk-problem-act" role="alert">
            <p>{error}</p>
            <Btn icon="refresh" onClick={refreshAll}>
              Try again
            </Btn>
          </div>
        )}

        {error && data && (
          <p className="dk-ap-why" role="status">Could not refresh. Showing the last available appeals.</p>
        )}

        {listMsg && (
          <p className={listMsg.ok ? 'dk-ap-ok' : 'dk-ap-err'} role="status">
            {listMsg.text}
          </p>
        )}

        {!data && error ? null : view === 'settings' ? (
          <AppealsSettingsPanel
            mode={settings.mode}
            about={settings.about}
            busy={busy === 'settings'}
            remoteOnly={remoteOnly}
            onSaved={refreshAll}
          />
        ) : (
          <>
            {items.length > 0 && (
              <div className="dk-filters" role="group" aria-label="Filter appeals">
                {FILTERS.map(([id, label]) => (
                  <button
                    key={id}
                    type="button"
                    className={filter === id ? 'dk-chip dk-chip-on' : 'dk-chip'}
                    onClick={() => setFilter(id)}
                  >
                    {label}
                  </button>
                ))}
              </div>
            )}

            {!data && (phase === 'idle' || phase === 'loading') ? (
              <p className="dk-empty">Reading appeals...</p>
            ) : items.length === 0 ? (
              <div className="dk-blank">
                <h2>No rejected clips yet.</h2>
                <p>When a marketplace rejects a clip, draft appeals and evidence appear here.</p>
                <div className="dk-acts">
                  <Btn icon="clips" main onClick={() => go('clips')}>Go to Clips</Btn>
                  <Btn icon="settings" onClick={() => setView('settings')}>Appeal settings</Btn>
                </div>
              </div>
            ) : shown.length === 0 ? (
              <div className="dk-acts">
                <p className="dk-empty">No appeals in this filter.</p>
                <Btn icon="undo" onClick={() => setFilter('all')}>Show all appeals</Btn>
              </div>
            ) : (
              <ul className="dk-ap-list">
                {shown.map((item) => {
                  const disp = appealStateDisplay(item)
                  const clipLabel = appealClipLabel(item)
                  const daysWords = appealDaysLeftWords(item, feed.now)
                  const change = appealChangeText(item)
                  const cardBusy =
                    busy === `send:${item.submission_id}` || busy === `skip:${item.submission_id}`
                  const canActCard = !item.remote_only && !item.already_tried
                  return (
                    <li key={item.submission_id} className="dk-ap-card">
                      <div className="dk-ap-card-head">
                        <button
                          type="button"
                          className="dk-ap-open-btn"
                          onClick={() => {
                            setOpenInEdit(false)
                            setOpenId(item.submission_id)
                          }}
                        >
                          <span className="dk-ap-title">{clipLabel}</span>
                          <span className="dk-ap-sub">
                            {item.campaign_title ?? item.campaign_id ?? 'Unknown campaign'}
                            {item.platform ? ` · ${platformName(item.platform)}` : ''}
                            {` · ${daysWords}`}
                          </span>
                        </button>
                        <div className="dk-ap-card-right">
                          <AppealStatePill item={item} />
                          {item.post_url && (
                            <Btn
                              icon="open"
                              onClick={() => openLink(item.post_url!)}
                              aria-label={`Open ${clipLabel}`}
                            >
                              Clip
                            </Btn>
                          )}
                        </div>
                      </div>

                      <p className="dk-ap-note">
                        <span className="dk-ap-lbl">Rejected:</span>{' '}
                        {item.rejection_note ?? 'No reason given.'}
                      </p>

                      {disp.why && (
                        <p className="dk-ap-note">
                          <span className="dk-ap-lbl">Why:</span> {disp.why}
                        </p>
                      )}

                      {change && (
                        <p className="dk-ap-note">
                          <span className="dk-ap-lbl">Changed for later clips:</span> {change}
                        </p>
                      )}

                      {canActCard && (item.can_send || item.can_skip) && (
                        <div className="ux-ap-quick" role="group" aria-label={`Quick actions for ${clipLabel}`}>
                          {item.can_send && (
                            <button
                              type="button"
                              className="ux-mini-btn ux-mini-btn-main"
                              disabled={cardBusy}
                              onClick={() => setQuickConfirm(item)}
                            >
                              Send appeal
                            </button>
                          )}
                          <button
                            type="button"
                            className="ux-mini-btn"
                            disabled={cardBusy}
                            onClick={() => {
                              setOpenInEdit(true)
                              setOpenId(item.submission_id)
                            }}
                          >
                            Edit draft
                          </button>
                          {item.can_skip && (
                            <button
                              type="button"
                              className="ux-mini-btn"
                              disabled={cardBusy}
                              onClick={() => void handleQuickSkip(item)}
                            >
                              Do not appeal
                            </button>
                          )}
                        </div>
                      )}
                    </li>
                  )
                })}
              </ul>
            )}
          </>
        )}
      </main>

      {openItem && (
        <AppealDetailSheet
          key={`${openItem.submission_id}-${openInEdit ? 'edit' : 'view'}`}
          item={openItem}
          now={feed.now}
          busy={busy}
          startEditing={openInEdit}
          onChanged={refreshAll}
          onClose={() => {
            setOpenId(null)
            setOpenInEdit(false)
          }}
        />
      )}

      {quickConfirm && (
        <SendConfirmDialog
          clipLabel={appealClipLabel(quickConfirm)}
          busy={busy === `send:${quickConfirm.submission_id}`}
          onConfirm={() => void handleQuickSend(quickConfirm)}
          onClose={() => setQuickConfirm(null)}
        />
      )}
    </Shell>
  )
}
