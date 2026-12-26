import { useCallback, useEffect, useMemo, useState } from 'react'
import { api } from '../api'
import { fmtAge, fmtCount, jobOf } from '../desk/model'
import type { Post } from '../desk/model'
import { openLink } from '../desk/source'
import { Btn, Meter, Sheet } from '../desk/ui'
import type { LoopLinked, LoopOverview, LoopUnlinked } from '../types'
import IgModal from './IgModal'

/**
 * Score check: the score we gave a clip against what Instagram did with it.
 * Every number carries the age of its reading. The scoring corrects itself once
 * enough results are in, and says so here.
 */

interface Props {
  canEdit: (post: Pick<Post, 'job'> & { editable?: boolean | null }) => boolean
  onEdit: (post: Pick<Post, 'job'> & { clipId?: string | null }) => void
}

const PARTS: [string, string][] = [
  ['hook', 'Hook'],
  ['funniness', 'Funny'],
  ['shock', 'Shock'],
  ['curiosity_gap', 'Curiosity'],
  ['value', 'Value']
]
const iso = (epoch: number | null | undefined) => (epoch ? new Date(epoch * 1000).toISOString() : null)
const num = (v: number | null | undefined) => (typeof v === 'number' && Number.isFinite(v) ? v : null)

function watched(row: LoopLinked): string {
  const ms = num(row.metrics?.ig_reels_avg_watch_time)
  if (ms === null) return 'Unknown'
  const s = ms / 1000
  return row.clip_duration ? `${s.toFixed(1)} s, ${Math.round((s / row.clip_duration) * 100)}%` : `${s.toFixed(1)} s`
}

function Pic({ path, alt = '' }: { path: string | null; alt?: string }) {
  return <span className="dk-thumb">{path && <img src={api.fileUrl(path)} alt={alt} loading="lazy" />}</span>
}

function Sparkline({ row }: { row: LoopLinked }) {
  const pts = row.snapshots.filter((p) => p.age_hours != null && p.views != null)
  if (pts.length < 2) return null
  const xs = pts.map((p) => p.age_hours!)
  const x0 = Math.min(...xs)
  const x1 = Math.max(...xs)
  const top = Math.max(1, ...pts.map((p) => p.views!))
  const d = pts
    .map((p, i) => `${i ? 'L' : 'M'}${(x1 > x0 ? ((p.age_hours! - x0) / (x1 - x0)) * 76 + 2 : 40).toFixed(1)},${(22 - (p.views! / top) * 20).toFixed(1)}`)
    .join('')
  return (
    <svg className="dk-spark" width="80" height="24" viewBox="0 0 80 24" aria-hidden="true">
      <path d={d} />
    </svg>
  )
}

/** Views have a very long tail, so this axis counts in powers of ten. */
function Scatter({ rows }: { rows: LoopLinked[] }) {
  const points = rows.filter((r) => num(r.metrics?.views) !== null && !r.media_deleted)
  if (points.length < 2) return null
  const W = 660
  const H = 280
  const views = points.map((p) => Math.max(1, p.metrics!.views!))
  const lo = Math.floor(Math.log10(Math.min(...views)))
  const hi = Math.max(lo + 1, Math.ceil(Math.log10(Math.max(...views) * 1.2)))
  const x = (score: number) => 64 + (score / 100) * (W - 84)
  const y = (v: number) => H - 44 - ((Math.log10(Math.max(1, v)) - lo) / (hi - lo)) * (H - 62)
  return (
    <svg className="dk-scatter" viewBox={`0 0 ${W} ${H}`} role="img" aria-label="Our score against the views on Instagram">
      {[0, 25, 50, 75, 100].map((s) => (
        <text key={s} x={x(s)} y={H - 24} textAnchor="middle">{s}</text>
      ))}
      {Array.from({ length: hi - lo + 1 }, (_, i) => 10 ** (lo + i)).map((v) => (
        <g key={v}>
          <line x1="64" x2={W - 16} y1={y(v)} y2={y(v)} className="dk-axis" />
          <text x="56" y={y(v) + 4} textAnchor="end">{fmtCount(v)}</text>
        </g>
      ))}
      <text x={x(50)} y={H - 4} textAnchor="middle">Our score</text>
      {points.map((p) => {
        const thumb = p.ig_thumb ?? p.clip_thumb
        const cx = x(p.reels_score)
        const cy = y(p.metrics!.views!)
        return (
          <g key={p.media_id}>
            <title>{`${p.summary || p.media_id}: score ${p.reels_score.toFixed(0)}, ${fmtCount(p.metrics!.views!)} views`}</title>
            {thumb ? (
              <image href={api.fileUrl(thumb)} x={cx - 10} y={cy - 17} width="20" height="34" preserveAspectRatio="xMidYMid slice" />
            ) : (
              <circle cx={cx} cy={cy} r="5" />
            )}
          </g>
        )
      })}
    </svg>
  )
}

export default function ScoreCheck({ canEdit, onEdit }: Props) {
  const [overview, setOverview] = useState<LoopOverview | null>(null)
  const [problem, setProblem] = useState<string | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const [syncing, setSyncing] = useState(false)
  const [busy, setBusy] = useState<string | null>(null)
  const [connecting, setConnecting] = useState(false)
  const [linking, setLinking] = useState<LoopUnlinked | null>(null)

  const refresh = useCallback(async () => {
    try {
      setOverview(await api.igOverview())
      setProblem(null)
    } catch (err) {
      setProblem(String(err))
    }
  }, [])

  const sync = useCallback(async () => {
    setSyncing(true)
    setNote(null)
    try {
      const s = await api.igSync()
      if (!s.ok) {
        if (s.error !== 'not_connected') setProblem(`Instagram could not be read: ${s.error ?? 'no reason given'}`)
      } else {
        const bits = [
          s.new_media ? `${s.new_media} new ${s.new_media === 1 ? 'reel' : 'reels'}` : null,
          s.snapshots_pulled ? `${s.snapshots_pulled} view ${s.snapshots_pulled === 1 ? 'count' : 'counts'} read` : null,
          s.fit?.applied ? `scoring corrected, version ${s.fit.version}` : null
        ].filter(Boolean)
        setNote(bits.length ? bits.join(', ') : 'Nothing new')
        await refresh()
      }
    } catch (err) {
      setProblem(`Instagram could not be read: ${err}`)
    } finally {
      setSyncing(false)
    }
  }, [refresh])

  useEffect(() => {
    refresh()
  }, [refresh])

  // opening the view reads Instagram when the last reading is over an hour old
  useEffect(() => {
    if (!overview?.connected) return
    if (!overview.last_synced_at || Date.now() / 1000 - overview.last_synced_at > 3600) sync()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [overview?.connected])

  const change = async (id: string, fn: () => Promise<unknown>) => {
    setBusy(id)
    try {
      await fn()
      setLinking(null)
      await refresh()
    } catch (err) {
      setProblem(String(err))
    } finally {
      setBusy(null)
    }
  }

  const free = useMemo(() => overview?.clip_library.filter((c) => !c.linked) ?? [], [overview])
  const top = Math.max(0, ...(overview?.linked ?? []).map((r) => r.metrics?.views ?? 0))

  if (!overview) {
    return problem ? (
      <div className="dk-blank" role="alert">
        <h2>The Instagram data cannot be read</h2>
        <p>{problem}</p>
        <Btn icon="refresh" main onClick={refresh}>
          Try again
        </Btn>
      </div>
    ) : (
      <div className="dk-ghost" aria-busy="true" aria-label="Reading the Instagram data" />
    )
  }

  const { calibration: calib, report } = overview
  const needed = calib.threshold ?? 20
  const have = calib.qualifying_outcomes ?? 0
  const start = calib.history[0]?.constants ?? {}

  return (
    <>
      {connecting && (
        <IgModal
          onClose={() => {
            setConnecting(false)
            refresh()
          }}
        />
      )}
      {linking && (
        <Sheet title="Which clip is this reel?" wide="wide" onClose={() => setLinking(null)}>
          {(close) => (
            <div className="dk-dialog-body">
              <h2>Which clip is this reel?</h2>
              <div className="dk-reel">
                <Pic path={linking.thumb} />
                <p>
                  {linking.caption || 'No caption'}
                  <small>{fmtAge(iso(linking.posted_at), Date.now())}</small>
                </p>
              </div>
              {free.length === 0 && <p className="dk-clear">Every clip is linked already</p>}
              <div className="dk-picks">
                {free.map((c) => (
                  <button
                    key={`${c.job_id}:${c.clip_index}`}
                    type="button"
                    disabled={busy !== null}
                    onClick={() => change(linking.media_id, () => api.igLink(c.job_id, c.clip_index, linking.media_id, 'manual'))}
                  >
                    <Pic path={c.thumb} />
                    <span>
                      {c.summary}
                      <small>Score {c.reels_score === null ? 'unknown' : c.reels_score.toFixed(0)}</small>
                    </span>
                  </button>
                ))}
              </div>
              <div className="dk-dialog-actions">
                <Btn icon="close" onClick={close}>
                  Close
                </Btn>
              </div>
            </div>
          )}
        </Sheet>
      )}

      <div className="dk-tools">
        <p className="dk-hint">
          {overview.connected
            ? `@${overview.username}, read ${overview.last_synced_at ? fmtAge(iso(overview.last_synced_at), Date.now()) : 'never'}`
            : 'Compares the score we gave a clip with its views on Instagram'}
        </p>
        {overview.connected ? (
          <Btn icon="refresh" main onClick={sync} disabled={syncing}>
            {syncing ? 'Reading' : 'Read Instagram'}
          </Btn>
        ) : (
          <Btn icon="plug" main onClick={() => setConnecting(true)}>
            Connect Instagram
          </Btn>
        )}
      </div>
      {problem && <p className="dk-problem" role="alert">{problem}</p>}
      {note && <p className="dk-note" role="status">{note}</p>}

      {overview.connected && overview.unlinked.length > 0 && (
        <section className="dk-section" aria-labelledby="dk-unlinked">
          <h2 id="dk-unlinked">Reels without a clip</h2>
          <ul className="dk-reels">
            {overview.unlinked.map((m) => {
              const s = m.suggestion
              return (
                <li key={m.media_id}>
                  <div className="dk-reel">
                    <Pic path={m.thumb} />
                    <p>
                      {m.caption || 'No caption'}
                      <small>{fmtAge(iso(m.posted_at), Date.now())}</small>
                    </p>
                    {s && <Pic path={s.clip_thumb} />}
                    {s && (
                      <p>
                        {s.clip_summary}
                        <small>
                          {(s.confidence * 100).toFixed(0)}% match
                          {s.clip_reels_score !== null && `, score ${s.clip_reels_score.toFixed(0)}`}
                        </small>
                      </p>
                    )}
                  </div>
                  <div className="dk-acts">
                    {s && (
                      <>
                        <Btn
                          icon="check"
                          main
                          disabled={busy === m.media_id}
                          onClick={() => change(m.media_id, () => api.igLink(s.job_id, s.clip_index, m.media_id, 'match_confirmed'))}
                        >
                          Same clip
                        </Btn>
                        <Btn
                          icon="close"
                          disabled={busy === m.media_id}
                          onClick={() => change(m.media_id, () => api.igReject(m.media_id, s.job_id, s.clip_index))}
                        >
                          Not this
                        </Btn>
                      </>
                    )}
                    {!s && (
                      <Btn icon="link" onClick={() => setLinking(m)}>
                        Choose clip
                      </Btn>
                    )}
                    {m.permalink && <Btn icon="open" aria-label="Open on Instagram" onClick={() => openLink(m.permalink!)} />}
                  </div>
                </li>
              )
            })}
          </ul>
        </section>
      )}

      <div className="dk-split">
        <section className="dk-section" aria-labelledby="dk-scatter">
          <h2 id="dk-scatter">Score and views</h2>
          {overview.linked.length > 1 ? (
            <Scatter rows={overview.linked} />
          ) : (
            <p className="dk-clear">Needs two linked reels. Post a clip on Instagram, read Instagram, then link it.</p>
          )}
        </section>
        <section className="dk-section" aria-labelledby="dk-calib">
          <h2 id="dk-calib">How well the score works</h2>
          {report.ready ? (
            <dl className="dk-facts">
              <div>
                <dt>Picks the better of two clips</dt>
                <dd>{report.pairwise_accuracy == null ? 'Unknown' : `${Math.round(report.pairwise_accuracy * 100)}%`}</dd>
              </div>
              <div>
                <dt>Rank match (Spearman)</dt>
                <dd>{report.spearman_rho ?? 'Unknown'}</dd>
              </div>
              <div>
                <dt>Based on</dt>
                <dd>{report.pairs} reels</dd>
              </div>
            </dl>
          ) : (
            <div className="dk-progress">
              <p>
                {have} of {needed} results
              </p>
              <Meter part={have / needed} />
              <small>The score corrects itself at {needed}</small>
            </div>
          )}
          <details className="dk-more-info">
            <summary>
              Weights, version {calib.active.version}
              {calib.active.version > 1 && calib.active.fitted_from_n ? `, from ${calib.active.fitted_from_n} reels` : ', standard'}
            </summary>
            <dl className="dk-facts">
              {Object.entries(calib.active.constants).map(([name, v]) => (
                <div key={name}>
                  <dt>{name.replace(/_/g, ' ')}</dt>
                  <dd>
                    {Number(v).toFixed(2)}
                    {v !== start[name] && start[name] !== undefined && <small>was {Number(start[name]).toFixed(2)}</small>}
                  </dd>
                </div>
              ))}
            </dl>
            {calib.history.length > 1 &&
              [...calib.history].reverse().map((v) => (
                <p key={v.version}>
                  <strong>Version {v.version}</strong> {v.note}
                  {v.pairwise_acc != null && `, better of two ${Math.round(v.pairwise_acc * 100)}%`}
                  {v.spearman_rho != null && `, rank match ${v.spearman_rho}`}
                  <small>{Object.entries(v.constants).map(([k, c]) => `${k.replace(/_/g, ' ')} ${Number(c).toFixed(2)}`).join(', ')}</small>
                </p>
              ))}
          </details>
        </section>
      </div>

      {overview.linked.length > 0 && (
        <table className="dk-table">
          <thead>
            <tr>
              <th scope="col">Clip</th>
              <th scope="col">Score</th>
              <th scope="col">Views</th>
              <th scope="col">Reach</th>
              <th scope="col">Watched</th>
              <th scope="col">Skipped</th>
              <th scope="col">Over time</th>
              <th scope="col">
                <span className="dk-hide">Actions</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {overview.linked.map((r) => {
              const job = { job: jobOf(r.job_id, r.clip_index) }
              const views = num(r.metrics?.views)
              const skip = num(r.metrics?.reels_skip_rate)
              return (
                <tr key={`${r.job_id}:${r.clip_index}`} className={r.media_deleted ? 'dk-gone' : undefined}>
                  <th scope="row">
                    <span className="dk-reel">
                      <Pic path={r.clip_thumb} />
                      {r.ig_thumb && r.ig_thumb !== r.clip_thumb && <Pic path={r.ig_thumb} />}
                      <span>
                        {r.summary || r.caption || r.media_id}
                        <small>
                          {PARTS.flatMap(([k, w]) => (r.subscores?.[k] != null ? [`${w} ${r.subscores[k].toFixed(1)}`] : [])).join(', ')}
                          {`, weights version ${r.config_version}`}
                        </small>
                        {r.media_deleted ? <small>Deleted on Instagram</small> : r.settling ? <small>Still counting, under 48 hours old</small> : null}
                      </span>
                    </span>
                  </th>
                  <td>{r.reels_score.toFixed(0)}</td>
                  <td>
                    {fmtCount(views)}
                    {views !== null && <Meter part={top ? views / top : 0} />}
                  </td>
                  <td>{fmtCount(num(r.metrics?.reach))}</td>
                  <td>{watched(r)}</td>
                  <td>{skip === null ? 'Unknown' : `${skip.toFixed(0)}%`}</td>
                  <td>
                    <Sparkline row={r} />
                    <small>{r.snapshot_count === 1 ? '1 reading' : `${r.snapshot_count} readings`}</small>
                  </td>
                  <td>
                    <div className="dk-acts">
                      {canEdit(job) && <Btn icon="edit" aria-label="Open in editor" onClick={() => onEdit(job)} />}
                      {r.permalink && <Btn icon="open" aria-label="Open on Instagram" onClick={() => openLink(r.permalink!)} />}
                      {r.media_id && (
                        <Btn
                          icon="close"
                          aria-label="Unlink this reel"
                          disabled={busy === r.media_id}
                          onClick={() => change(r.media_id!, () => api.igUnlink(r.media_id!))}
                        />
                      )}
                    </div>
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      )}
    </>
  )
}
