let latest = 0

/**
 * Runs one choice of the AI. `newest` is false when the person chose again meanwhile: a late answer to
 * the older choice then changes nothing on the screen (UX72).
 */
export async function engineChoice<T>(run: () => Promise<T>): Promise<{ answer: T; newest: boolean }> {
  const mine = ++latest
  const answer = await run()
  return { answer, newest: mine === latest }
}
