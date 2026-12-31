// The AI chat (CHAT rules in docs/INVARIANTS.md).

export type StepState = 'done' | 'now' | 'todo' | 'blocked'
export type ClipFilter = 'ready' | 'posted' | 'held' | 'made'
export type CampaignFilter = 'joined' | 'open' | 'all'

export const ACTIONS = ['join', 'work', 'skip', 'make_clips', 'queue', 'post_now', 'add_campaign', 'connect_account', 'connect_ai'] as const
export type ActionKind = (typeof ACTIONS)[number]

export type Block =
  | { type: 'text'; text: string }
  | { type: 'overview' }
  | { type: 'money' }
  | { type: 'health'; account?: string }
  | { type: 'campaign'; campaign: string }
  | { type: 'campaign_list'; filter?: CampaignFilter }
  | { type: 'compare'; campaigns: string[] }
  | { type: 'clips'; campaign?: string; account?: string; state?: ClipFilter }
  | { type: 'views'; account?: string; days?: 7 | 14 | 30 }
  | { type: 'steps'; items: { label: string; state: StepState }[] }
  | { type: 'choices'; options: { label: string; say: string }[] }
  | { type: 'action'; action: ActionKind; campaign?: string; clip?: string; account?: string }

export interface ToolStep {
  label: string
  status: 'running' | 'done' | 'failed'
}

export interface Message {
  id: string
  role: 'user' | 'assistant'
  text: string
  blocks: Block[]
  steps: ToolStep[]
  /** a turn that did not finish: the line shown, and the text to send again */
  error?: { text: string; retry: string; connect?: boolean; topUp?: string }
  stopped?: boolean
}

export interface ActionState {
  status: 'running' | 'done' | 'failed' | 'unknown'
  note: string
  /** when the tap was made, to tell what it started from what was there before */
  at?: number
  /** the account a post or queue tap targeted */
  account?: string
}

export interface Session {
  version: 1
  messages: Message[]
  /** buttons that already ran, by action key */
  actions: Record<string, ActionState>
}
