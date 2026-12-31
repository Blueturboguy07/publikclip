import { AiKeysPanel } from './AiKeysPanel'
import { SettingsSheet } from './SettingsSheet'

export { AiKeysPanel }

interface Props {
  onClose: () => void
}

/** Shortcut to the unified Settings sheet on the AI and keys tab (UX1). */
export default function KeyModal({ onClose }: Props) {
  return <SettingsSheet open initialTab="ai" onClose={onClose} />
}
