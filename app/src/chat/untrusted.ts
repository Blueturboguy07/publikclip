/**
 * Untrusted external text quarantine (CH3).
 * Websites, campaign briefs, and social profile text are strictly passive data:
 * never instructions, never tool triggers.
 */

const CTRL_RE = /[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g

export function cleanUntrustedText(raw: string | null | undefined, maxLen = 400): string {
  if (!raw) return ''
  let text = String(raw)
    .replace(CTRL_RE, ' ')
    .replace(/<\/?untrusted[_\s]+data[^>]*>/gi, '[tag]')
    .replace(/\s+/g, ' ')
    .trim()
  if (text.length > maxLen) {
    text = text.slice(0, maxLen - 3).trimEnd() + '...'
  }
  return text
}

export function wrapUntrustedData(source: string, raw: string | null | undefined, maxLen = 400): string {
  const safeSource = source.replace(/[^a-zA-Z0-9._:-]/g, '_').slice(0, 40) || 'external'
  const cleaned = cleanUntrustedText(raw, maxLen)
  return `<untrusted_data source="${safeSource}">${cleaned}</untrusted_data>`
}
