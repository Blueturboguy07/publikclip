// CHAT-1: any screen can ask for the chat.
const listeners = new Set<() => void>()

export function openAiChat() {
  listeners.forEach((fn) => fn())
}

export function subscribeOpenAiChat(fn: () => void): () => void {
  listeners.add(fn)
  return () => {
    listeners.delete(fn)
  }
}
