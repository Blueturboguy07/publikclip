import { text } from './model'
import type { RawStatus } from './types'

/** any number of leading "@" is none here; one is put back where the platform shows it */
export const bareHandle = (v: unknown): string => text(v)?.replace(/^@+/, '') ?? ''

/** The handle the bot sends, else the id itself. */
export function accountName(id: string, status?: RawStatus | null): string {
  const a = (Array.isArray(status?.accounts) ? status.accounts : []).find((x) => x?.account === id)
  const sent = bareHandle(a?.handle)
  return sent ? (a?.platform === 'instagram' ? `@${sent}` : sent) : id
}
