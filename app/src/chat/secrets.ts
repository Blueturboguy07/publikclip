/**
 * Secret, password, and 2FA code blocker for chat setup (CH5).
 * Runs BEFORE any text is added to chat history, saved to disk, or sent to any model.
 */

export interface SecretDetection {
  blocked: true
  kind: 'api_key' | 'password' | 'otp_code' | 'private_key'
  guidance: string
  action: 'open_key_modal' | 'use_browser_window'
}

const KEY_PREFIX_RE =
  /(?:^|[\s"'=,;:(])(pk_(?:live|test)?_[A-Za-z0-9._-]{10,}|pk_[A-Za-z0-9._-]{14,}|AIza[A-Za-z0-9_-]{20,}|sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{16,}|xox[baprs]-[A-Za-z0-9-]{14,})/
const BEARER_RE = /\bBearer\s+[A-Za-z0-9._~+/=-]{16,}\b/i
const PRIVATE_KEY_RE = /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/i
const KEY_ASSIGN_RE = /\b(?:api[_ -]?key|secret[_ -]?key|access[_ -]?token|gemini[_ -]?key)\s*(?:is|:|=)\s*["']?[A-Za-z0-9._~+/=-]{12,}["']?/i

const PASSWORD_RE = /\b(?:password|passcode|passwd|my\s+pw|pw|pin)\s*(?:is|:|=|-)\s*["']?([^\s"',.!]{4,})["']?/i
const BENIGN_PASSWORD_WORDS = new Set([
  'manager',
  'reset',
  'window',
  'prompt',
  'screen',
  'help',
  'box',
  'field',
  'page',
  'required',
  'never',
  'none',
  'here',
  'there',
  'missing',
  'wrong'
])

const OTP_RE =
  /\b(?:2fa|otp|verification\s+code|security\s+code|sign[\s-]?in\s+code|login\s+code|auth\s+code|my\s+code|code)\s*(?:is|:|=|-)?\s*#?(\d{4,8})\b/i

const STANDALONE_OTP_RE = /^\s*\d{6}\s*$/

export function detectSecretInMessage(raw: string): SecretDetection | null {
  const text = raw.trim()
  if (!text) return null

  if (PRIVATE_KEY_RE.test(text)) {
    return {
      blocked: true,
      kind: 'private_key',
      guidance: 'Private keys are never entered in chat. That text was not sent or saved.',
      action: 'open_key_modal'
    }
  }

  if (KEY_PREFIX_RE.test(text) || BEARER_RE.test(text) || KEY_ASSIGN_RE.test(text)) {
    return {
      blocked: true,
      kind: 'api_key',
      guidance: 'Never paste API keys in chat. That text was not sent or saved. Use the Enter Gemini key button or Settings instead.',
      action: 'open_key_modal'
    }
  }

  const pwMatch = text.match(PASSWORD_RE)
  if (pwMatch && pwMatch[1]) {
    const val = pwMatch[1].toLowerCase()
    if (!BENIGN_PASSWORD_WORDS.has(val)) {
      return {
        blocked: true,
        kind: 'password',
        guidance: 'Never type passwords or PINs in chat. That text was not sent or saved. Sign in only inside the browser window when it opens.',
        action: 'use_browser_window'
      }
    }
  }

  if (OTP_RE.test(text) || STANDALONE_OTP_RE.test(text)) {
    return {
      blocked: true,
      kind: 'otp_code',
      guidance: 'Never type sign-in or 2FA codes in chat. That text was not sent or saved. Enter verification codes directly in the browser sign-in window.',
      action: 'use_browser_window'
    }
  }

  return null
}
