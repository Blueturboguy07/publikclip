import { useEffect, useMemo, useRef, useState } from 'react'
import { openUrl } from '@tauri-apps/plugin-opener'
import { bot } from '../api'
import { sourceName } from '../desk/campaigns'
import { missingRuleLink, pastedSource, PASTED_PLATFORMS, readPastedTerms, webLink } from '../desk/pastedCampaign'
import type { PastedTerms } from '../desk/pastedCampaign'
import { isTauriRuntime } from '../editor/bridge'
import { Btn, platformName, Sheet } from '../desk/ui'

const FIELDS = [
  ['cpm', 'Pay per 1,000 views ($)'],
  ['minViews', 'Minimum views'],
  ['cap', 'Cap per post ($)'],
  ['budget', 'Budget left ($)'],
  ['end', 'End date']
] as const

export function PastedCampaignSheet({ onClose, onSaved }: { onClose: () => void; onSaved: () => void }) {
  const [link, setLink] = useState('')
  const [brief, setBrief] = useState('')
  const [edits, setEdits] = useState<Partial<PastedTerms>>({})
  const [documents, setDocuments] = useState<Record<string, string>>({})
  const [reason, setReason] = useState('')
  const [documentLink, setDocumentLink] = useState<string | null>(null)
  const [held, setHeld] = useState(false)
  const [saving, setSaving] = useState(false)
  const running = useRef(false)
  const source = pastedSource(link)
  const read = useMemo(() => readPastedTerms(brief), [brief])
  const terms = { ...read, ...edits }
  const documentText = useRef<HTMLTextAreaElement>(null)

  useEffect(() => {
    if (documentLink) documentText.current?.focus()
  }, [documentLink])

  const change = <K extends keyof PastedTerms>(key: K, value: PastedTerms[K]) =>
    setEdits((old) => ({ ...old, [key]: value }))

  async function save(close: () => void) {
    if (running.current) return
    if (!source || !terms.title.trim() || !terms.platforms.length) {
      setHeld(false)
      setReason(!source ? 'Paste a CLIPPING, Try Shoot, or Promote.fun campaign link.' : 'Enter a title and choose at least one platform.')
      return
    }
    const footage = [...new Set(terms.footage.split('\n').map((url) => url.trim()).filter(Boolean))]
    if (footage.length > 12 || footage.some((url) => !webLink(url))) {
      setHeld(false)
      setReason('Enter up to 12 footage links, one web link per line.')
      return
    }
    running.current = true
    setSaving(true)
    try {
      const docs = Object.entries(documents).filter(([, text]) => text.trim())
      const result = await bot.campaignAdd(source, link.trim().replace(/^https:/i, 'https:'), brief, terms, footage, docs)
      if (result.ok) {
        onSaved()
        if (result.status === 'added') {
          close()
          return
        }
      }
      const why = result.ok ? result.reason ?? '' : result.error
      setReason(why)
      setHeld(result.ok)
      if (result.ok) setDocumentLink(missingRuleLink(why))
    } catch {
      setHeld(false)
      setReason('Could not reach the posting bot.')
    } finally {
      running.current = false
      setSaving(false)
    }
  }

  return (
    <Sheet title="Add a campaign" onClose={onClose} dismissible={!saving}>
      {(close) => (
        <form className="dk-dialog-body ux-pasted-form" onSubmit={(e) => { e.preventDefault(); void save(close) }}>
          <h2>Add a campaign</h2>
          <fieldset disabled={saving} className="ux-pasted-fields">
            <label>
              <span>Campaign link{source && <small> · {sourceName(source)}</small>}</span>
              <input type="url" required value={link} maxLength={2048} placeholder="https://" onChange={(e) => {
                setLink(e.currentTarget.value)
                setDocumentLink(null)
                setDocuments({})
                setHeld(false)
                setReason('')
              }} />
            </label>
            <label>Campaign text
              <textarea rows={3} value={brief} maxLength={20000} onChange={(e) => {
                setBrief(e.currentTarget.value)
                setDocumentLink(null)
                setDocuments({})
                setHeld(false)
                setReason('')
              }} />
            </label>
            <label>Title
              <input required value={terms.title} maxLength={200} onChange={(e) => change('title', e.currentTarget.value)} />
            </label>
            <fieldset className="ux-pasted-platforms">
              <legend>Platforms</legend>
              {PASTED_PLATFORMS.map((p) => (
                <label key={p}>
                  <input type="checkbox" checked={terms.platforms.includes(p)} onChange={(e) => {
                    change('platforms', e.currentTarget.checked ? [...terms.platforms, p] : terms.platforms.filter((item) => item !== p))
                  }} />
                  {platformName(p)}
                </label>
              ))}
            </fieldset>
            <div className="ux-pasted-terms">
              {FIELDS.map(([key, label]) => (
                <label key={key}>{label}
                  <input value={terms[key]} inputMode={key === 'end' ? 'text' : key === 'minViews' ? 'numeric' : 'decimal'}
                    maxLength={key === 'end' ? 40 : 24} placeholder={key === 'end' ? 'YYYY-MM-DD' : undefined}
                    onChange={(e) => change(key, e.currentTarget.value)} />
                </label>
              ))}
            </div>
            <label>Footage links
              <textarea rows={2} value={terms.footage} placeholder="One link per line"
                onChange={(e) => change('footage', e.currentTarget.value)} />
            </label>
            {documentLink && (
              <label>Paste the rules from this link
                <a href={documentLink} target="_blank" rel="noreferrer" onClick={(e) => {
                  if (isTauriRuntime()) {
                    e.preventDefault()
                    void openUrl(documentLink).catch(() => undefined)
                  }
                }}>{documentLink}</a>
                <textarea ref={documentText} rows={3} value={documents[documentLink] ?? ''} maxLength={20000}
                  onChange={(e) => {
                    const value = e.currentTarget.value
                    setDocuments((old) => ({ ...old, [documentLink]: value }))
                  }} />
              </label>
            )}
          </fieldset>
          {reason && <p className={held ? 'dk-note' : 'dk-problem'} role={held ? 'status' : 'alert'}>{reason}</p>}
          <div className="dk-dialog-actions">
            <Btn icon="check" main type="submit" disabled={saving}>{saving ? 'Saving...' : 'Save campaign'}</Btn>
            <Btn icon="close" onClick={close} disabled={saving}>{held ? 'Close' : 'Cancel'}</Btn>
          </div>
        </form>
      )}
    </Sheet>
  )
}

export function EndPastedCampaignSheet({ id, title, onClose, onEnded }: {
  id: string; title: string; onClose: () => void; onEnded: () => void
}) {
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState('')
  const running = useRef(false)

  async function end() {
    if (running.current) return
    running.current = true
    setBusy(true)
    setProblem('')
    try {
      const result = await bot.campaignEnd(id)
      if (result.ok) onEnded()
      else setProblem(result.error)
    } catch {
      setProblem('Could not reach the posting bot.')
    } finally {
      running.current = false
      setBusy(false)
    }
  }

  return (
    <Sheet title="End campaign?" onClose={onClose} dismissible={!busy}>
      {(close) => (
        <div className="dk-dialog-body">
          <h2>End campaign?</h2>
          <p>{title} will stop getting new clips. You can still hand in posted clips. Ending is permanent.</p>
          {problem && <p className="dk-problem" role="alert">{problem}</p>}
          <div className="dk-dialog-actions">
            <Btn icon="close" onClick={close} disabled={busy}>Cancel</Btn>
            <Btn icon="check" main disabled={busy} onClick={() => void end()}>{busy ? 'Ending...' : 'End campaign'}</Btn>
          </div>
        </div>
      )}
    </Sheet>
  )
}
