import { render } from '@testing-library/react'
import { vi } from 'vitest'
import Campaigns from '../src/components/Campaigns'
import Clips from '../src/components/Clips'
import Home from '../src/components/Home'
import Research from '../src/components/Research'
import { useDesk } from '../src/desk/useDesk'
import { useMarket } from '../src/desk/useMarket'

export const go = vi.fn()
export const onEdit = vi.fn()

function Screen({ name, campaign }: { name: 'home' | 'clips' | 'campaigns' | 'research'; campaign: string | null }) {
  const feed = useDesk()
  const market = useMarket()
  if (name === 'home') return <Home feed={feed} go={go} canEdit={p => !!p.job} onEdit={onEdit} />
  if (name === 'clips') return <Clips feed={feed} market={market} go={go} campaign={campaign} canEdit={p => !!p.job} onEdit={onEdit} />
  if (name === 'campaigns') return <Campaigns feed={feed} market={market} go={go} find={null} onClipCampaign={vi.fn()} />
  return <Research feed={feed} market={market} go={go} onQueue={vi.fn()} />
}

export const show = (name: 'home' | 'clips' | 'campaigns' | 'research', campaign: string | null = null) => render(<Screen name={name} campaign={campaign} />)
