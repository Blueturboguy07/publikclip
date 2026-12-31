import { useEffect, useRef, useState } from 'react'
import { listen } from '@tauri-apps/api/event'
import { open } from '@tauri-apps/plugin-dialog'
import { api } from '../api'
import {
  audioAddOnline,
  audioBootstrap,
  audioImport,
  audioKeys,
  audioList,
  audioRemove,
  audioSaveKey,
  audioSearchOnline,
  isTauriRuntime,
  mediaUrl
} from '../editor/bridge'
import type { AudioKeysStatus, LibraryItem, OnlineAudioResult, PipelineEvent } from '../types'

/**
 * Music & SFX library panel for the Sound tab of the clip editor.
 * Two tabs: "Library" (local files, search/filter, click "Add" or drag onto
 * the audio track) and "Online" (CC-licensed Freesound/Jamendo search).
 */

interface Props {
  onClose: () => void
  onLibraryChanged: () => void
  onAddToClip?: (item: LibraryItem) => void
}

type Tab = 'library' | 'online'

function fmtDur(s: number): string {
  const m = Math.floor(s / 60)
  const sec = Math.round(s % 60)
  return m > 0 ? `${m}:${String(sec).padStart(2, '0')}` : `${sec}s`
}

function licenceClass(licence: string | null): string {
  if (!licence) return ''
  if (licence === 'CC0-1.0') return 'lib-licence-cc0'
  if (licence.startsWith('CC-BY')) return 'lib-licence-ccby'
  return ''
}

export default function AudioPanel({ onClose, onLibraryChanged, onAddToClip }: Props) {
  const [tab, setTab] = useState<Tab>('library')
  const [playingKey, setPlayingKey] = useState<string | null>(null)

  const [items, setItems] = useState<LibraryItem[]>([])
  const [kindFilter, setKindFilter] = useState<'' | 'music' | 'sfx'>('')
  const [query, setQuery] = useState('')
  const [importing, setImporting] = useState(false)
  const [libraryEmpty, setLibraryEmpty] = useState<boolean | null>(null)
  const [bootstrapping, setBootstrapping] = useState(false)
  const bootstrappingRef = useRef(bootstrapping)
  bootstrappingRef.current = bootstrapping
  const [bootstrapMsg, setBootstrapMsg] = useState('')

  function reloadLibrary() {
    void audioList(kindFilter || undefined, query || undefined).then((r) => setItems(r.items))
    void audioList().then((r) => setLibraryEmpty(r.items.length === 0))
  }

  useEffect(() => {
    reloadLibrary()
  }, [kindFilter, query])

  useEffect(() => {
    if (!isTauriRuntime()) return
    let un: (() => void) | null = null
    let disposed = false
    listen<PipelineEvent>('pipeline-event', ({ payload }) => {
      // A process that could not start or that crashed names no stage.
      const died = bootstrappingRef.current && !payload.run && (payload.event === 'exited' || payload.ok === false)
      if (payload.stage !== 'bootstrap' && !died) return
      if (payload.event === 'progress') setBootstrapMsg(payload.message ?? '')
      else {
        setBootstrapping(false)
        // After a good end the last progress line stays: how many items came.
        if (!payload.ok) setBootstrapMsg(payload.error ?? 'The download stopped. Try again.')
        reloadLibrary()
        onLibraryChanged()
      }
    }).then((u) => {
      if (disposed) u()
      else un = u
    })
    return () => {
      disposed = true
      un?.()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  async function doImport(kind: 'music' | 'sfx') {
    if (!isTauriRuntime()) {
      setStatusMsg('Use desktop app to import local files from disk.')
      return
    }
    const chosen = await open({
      multiple: true,
      filters: [{ name: 'Audio', extensions: ['mp3', 'wav', 'flac', 'ogg', 'm4a', 'aac'] }]
    })
    if (!chosen) return
    const paths = Array.isArray(chosen) ? chosen : [chosen]
    setImporting(true)
    setStatusMsg('')
    const res = await audioImport(paths, kind)
    setImporting(false)
    if (res.ok) {
      const added = res.items.length
      setStatusMsg(`Imported ${added} ${kind} file${added === 1 ? '' : 's'}`)
      reloadLibrary()
      onLibraryChanged()
    } else {
      setStatusMsg(res.error ?? 'Import failed')
    }
  }

  async function doBootstrap() {
    setBootstrapping(true)
    setBootstrapMsg('Starting download...')
    if (isTauriRuntime()) {
      api.runAudioBootstrap().catch((e) => {
        setBootstrapping(false)
        setBootstrapMsg(String(e) || 'The download stopped. Try again.')
      })
      return
    }
    try {
      await audioBootstrap((msg, done) => {
        setBootstrapMsg(msg)
        if (done) {
          setBootstrapping(false)
          reloadLibrary()
          onLibraryChanged()
        }
      })
    } catch (e) {
      setBootstrapMsg(String(e) || 'The download stopped. Try again.')
      setBootstrapping(false)
    }
  }

  async function doRemove(id: string) {
    await audioRemove(id)
    reloadLibrary()
    onLibraryChanged()
  }

  const [onlineKind, setOnlineKind] = useState<'music' | 'sfx'>('sfx')
  const [onlineQuery, setOnlineQuery] = useState('')
  const [cc0Only, setCc0Only] = useState(false)
  const [results, setResults] = useState<OnlineAudioResult[]>([])
  const [searching, setSearching] = useState(false)
  const [addingId, setAddingId] = useState<string | null>(null)
  const [statusMsg, setStatusMsg] = useState('')
  const [keys, setKeys] = useState<AudioKeysStatus | null>(null)
  const [showKeys, setShowKeys] = useState(false)
  const [fsKey, setFsKey] = useState('')
  const [jmKey, setJmKey] = useState('')

  useEffect(() => {
    if (tab === 'online') void audioKeys().then(setKeys)
  }, [tab])

  async function doSearch() {
    if (!onlineQuery.trim()) return
    setSearching(true)
    setStatusMsg('')
    const res = await audioSearchOnline(onlineQuery.trim(), onlineKind, cc0Only)
    setSearching(false)
    if (res.ok) {
      setResults(res.results)
      if (!res.results.length) setStatusMsg('No results found')
    } else {
      setStatusMsg(res.error ?? 'Search failed')
    }
  }

  async function doAddOnline(item: OnlineAudioResult) {
    const key = `${item.source}:${item.source_id}`
    setAddingId(key)
    setStatusMsg('')
    const res = await audioAddOnline(item)
    setAddingId(null)
    if (res.ok) {
      setStatusMsg(`Added "${item.name}" to library`)
      reloadLibrary()
      onLibraryChanged()
    } else {
      setStatusMsg(res.error ?? 'Download failed')
    }
  }

  async function saveKeys() {
    if (fsKey.trim()) await audioSaveKey('freesound', fsKey.trim())
    if (jmKey.trim()) await audioSaveKey('jamendo', jmKey.trim())
    setFsKey('')
    setJmKey('')
    setKeys(await audioKeys())
    setShowKeys(false)
  }

  const [audioEl] = useState(() => new Audio())
  useEffect(() => () => {
    audioEl.pause()
  }, [audioEl])

  function togglePreview(key: string, src: string) {
    if (playingKey === key) {
      audioEl.pause()
      setPlayingKey(null)
      return
    }
    if (!src) {
      setStatusMsg('No audio preview URL for this sample.')
      return
    }
    audioEl.src = src
    audioEl.onended = () => setPlayingKey(null)
    void audioEl.play().catch(() => setPlayingKey(null))
    setPlayingKey(key)
  }

  const needKey =
    keys &&
    ((onlineKind === 'sfx' && !keys.has_freesound_key) ||
      (onlineKind === 'music' && !keys.has_jamendo_key))

  return (
    <aside className="lib-panel" aria-label="Audio library">
      <header className="lib-head">
        <div className="lib-tabs">
          <button
            type="button"
            className={`lib-tab ${tab === 'library' ? 'lib-tab-on' : ''}`}
            onClick={() => setTab('library')}
          >
            LIBRARY ({items.length})
          </button>
          <button
            type="button"
            className={`lib-tab ${tab === 'online' ? 'lib-tab-on' : ''}`}
            onClick={() => setTab('online')}
          >
            ONLINE
          </button>
        </div>
        <button type="button" className="btn-ghost" onClick={onClose}>
          CLOSE
        </button>
      </header>

      {tab === 'library' ? (
        <div className="lib-body">
          <div className="lib-controls">
            <input
              className="lib-search"
              placeholder="Filter library..."
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
            <div className="lib-kind-row">
              {(['', 'music', 'sfx'] as const).map((k) => (
                <button
                  type="button"
                  key={k || 'all'}
                  className={`opt ${kindFilter === k ? 'opt-on' : ''}`}
                  onClick={() => setKindFilter(k)}
                >
                  {k || 'all'}
                </button>
              ))}
            </div>
            <div className="lib-import-row">
              <button
                type="button"
                className="btn-ghost"
                disabled={importing}
                onClick={() => void doImport('music')}
              >
                + IMPORT MUSIC
              </button>
              <button
                type="button"
                className="btn-ghost"
                disabled={importing}
                onClick={() => void doImport('sfx')}
              >
                + IMPORT SFX
              </button>
            </div>
          </div>

          {statusMsg && <div className="lib-status">{statusMsg}</div>}
          {!libraryEmpty && bootstrapMsg && <div className="lib-status">{bootstrapMsg}</div>}

          {libraryEmpty ? (
            <div className="lib-empty">
              <p>Your library is empty.</p>
              <button
                type="button"
                className="btn-primary"
                disabled={bootstrapping}
                onClick={() => void doBootstrap()}
              >
                {bootstrapping ? 'DOWNLOADING...' : 'GET STARTER PACK'}
              </button>
              {bootstrapMsg && <div className="lib-status">{bootstrapMsg}</div>}
            </div>
          ) : (
            <ul className="lib-list">
              {items.map((item) => {
                const key = `lib:${item.id}`
                return (
                  <li
                    key={item.id}
                    className={`lib-item lib-item-${item.kind}`}
                    draggable
                    onDragStart={(e) => {
                      e.dataTransfer.setData('application/x-publikclip-audio', JSON.stringify(item))
                      e.dataTransfer.effectAllowed = 'copy'
                    }}
                  >
                    <button
                      type="button"
                      className="lib-play"
                      onClick={() => togglePreview(key, mediaUrl(item.path))}
                      title="Preview"
                    >
                      {playingKey === key ? '||' : '>'}
                    </button>
                    <div className="lib-meta">
                      <div className="lib-name">{item.name}</div>
                      <div className="lib-sub">
                        <span className={`lib-badge lib-badge-${item.kind}`}>{item.kind}</span>
                        <span>{fmtDur(item.duration)}</span>
                        {item.bpm ? <span>{Math.round(item.bpm)} bpm</span> : null}
                        {item.licence && (
                          <span className={`lib-licence ${licenceClass(item.licence)}`}>
                            {item.licence}
                          </span>
                        )}
                      </div>
                    </div>
                    {onAddToClip && (
                      <button
                        type="button"
                        className="ed-btn ed-btn-sm"
                        onClick={() => onAddToClip(item)}
                      >
                        Add
                      </button>
                    )}
                    <button
                      type="button"
                      className="lib-del"
                      onClick={() => void doRemove(item.id)}
                      title="Remove from library"
                    >
                      x
                    </button>
                  </li>
                )
              })}
              {!items.length && <li className="lib-none">No matches</li>}
            </ul>
          )}
        </div>
      ) : (
        <div className="lib-body">
          <div className="lib-controls">
            <div className="lib-kind-row">
              <button
                type="button"
                className={`opt ${onlineKind === 'sfx' ? 'opt-on' : ''}`}
                onClick={() => setOnlineKind('sfx')}
              >
                SFX (Freesound)
              </button>
              <button
                type="button"
                className={`opt ${onlineKind === 'music' ? 'opt-on' : ''}`}
                onClick={() => setOnlineKind('music')}
              >
                MUSIC (Jamendo)
              </button>
              <button
                type="button"
                className="btn-ghost lib-keys-btn"
                onClick={() => setShowKeys((s) => !s)}
              >
                KEYS
              </button>
            </div>

            {showKeys || needKey ? (
              <div className="lib-keys">
                <p className="lib-keys-note">
                  {onlineKind === 'sfx' ? 'Freesound' : 'Jamendo'} needs a free API key.
                </p>
                <input
                  className="lib-search"
                  placeholder={keys?.has_freesound_key ? 'Freesound key (saved)' : 'Freesound API key'}
                  value={fsKey}
                  onChange={(e) => setFsKey(e.target.value)}
                />
                <input
                  className="lib-search"
                  placeholder={keys?.has_jamendo_key ? 'Jamendo client_id (saved)' : 'Jamendo client_id'}
                  value={jmKey}
                  onChange={(e) => setJmKey(e.target.value)}
                />
                <button type="button" className="btn-primary" onClick={() => void saveKeys()}>
                  SAVE KEYS
                </button>
                {!bootstrapping && bootstrapMsg && <span>{bootstrapMsg}</span>}
              </div>
            ) : null}

            <div className="lib-search-row">
              <input
                className="lib-search"
                placeholder={onlineKind === 'sfx' ? 'whoosh, riser, pop...' : 'lofi, tension, upbeat...'}
                value={onlineQuery}
                onChange={(e) => setOnlineQuery(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') void doSearch()
                }}
              />
              <button
                type="button"
                className="btn-primary"
                disabled={searching || !onlineQuery.trim()}
                onClick={() => void doSearch()}
              >
                {searching ? '...' : 'SEARCH'}
              </button>
            </div>

            <label className="lib-cc0">
              <input
                type="checkbox"
                checked={cc0Only}
                onChange={(e) => setCc0Only(e.target.checked)}
              />
              CC0 only
            </label>
          </div>

          {statusMsg && <div className="lib-status">{statusMsg}</div>}

          <ul className="lib-list">
            {results.map((r) => {
              const key = `${r.source}:${r.source_id}`
              return (
                <li key={key} className={`lib-item lib-item-${r.kind}`}>
                  <button
                    type="button"
                    className="lib-play"
                    onClick={() => togglePreview(key, r.download_url)}
                    title="Preview"
                  >
                    {playingKey === key ? '||' : '>'}
                  </button>
                  <div className="lib-meta">
                    <div className="lib-name">{r.name}</div>
                    <div className="lib-sub">
                      <span>{fmtDur(r.duration)}</span>
                      <span className={`lib-licence ${licenceClass(r.licence)}`}>{r.licence}</span>
                    </div>
                  </div>
                  <button
                    type="button"
                    className="btn-ghost lib-add"
                    disabled={addingId === key}
                    onClick={() => void doAddOnline(r)}
                  >
                    {addingId === key ? '...' : '+ ADD'}
                  </button>
                </li>
              )
            })}
          </ul>
        </div>
      )}
    </aside>
  )
}
