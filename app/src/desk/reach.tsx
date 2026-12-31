import { fmtCount, num, plural, text } from './model'
import type { AccountReach } from './types'

export function reachLabel(reach?: AccountReach | null): string | null {
  if (reach?.state === 'likely_shadowbanned') return 'Likely shadowbanned'
  if (reach?.state === 'low') return 'Low views'
  return null
}

export function reachViews(reach?: AccountReach | null): string | null {
  if (!reachLabel(reach) || !Array.isArray(reach?.views)) return null
  const views = reach.views.flatMap((value) => num(value) ?? [])
  if (views.length === 0) return null
  return `Last ${plural(views.length, 'clip')}: ${views.map(fmtCount).join(', ')} views`
}

export function ReachMark({ reach }: { reach?: AccountReach | null }) {
  const label = reachLabel(reach)
  if (!label) return null
  return <span className={`dk-reach-mark dk-reach-${reach?.state}`}>{label}</span>
}

export function ReachDetails({ reach, advicePlatform }: { reach?: AccountReach | null; advicePlatform?: string }) {
  if (!reach || !reachLabel(reach)) return null
  const recent = reachViews(reach)
  const reason = text(reach.reason)
  const clipAdvice = advicePlatform !== undefined && reach.state === 'likely_shadowbanned'
  const suggestions = clipAdvice
    ? [
        'Send an appeal if the platform shows a restriction.',
        'Try changing the niche of your next clips.',
        ...(['instagram', 'reels'].includes(advicePlatform.toLowerCase()) ? ['Follow and follow back relevant accounts on Instagram.'] : [])
      ]
    : Array.isArray(reach.suggestions) ? reach.suggestions.flatMap((idea) => text(idea?.text) ?? []) : []
  const median = num(reach.median)
  const sampled = num(reach.sampled)
  return (
    <div className="dk-reach-details">
      {clipAdvice && <p>Likely shadowbanned</p>}
      {recent && <p>{recent}</p>}
      {median !== null && sampled !== null && <p>{fmtCount(median)} median views across {plural(sampled, 'sampled clip')}</p>}
      {reach.state === 'likely_shadowbanned' && <p>Inferred from recent views. An account restriction is unverified.</p>}
      {reason && <p>{reason}</p>}
      {suggestions.length > 0 && (
        <ul>{suggestions.map((suggestion, index) => <li key={index}>{suggestion}</li>)}</ul>
      )}
    </div>
  )
}
