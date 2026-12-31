// The Clips screen as a person uses it: cards, "View details", the three-dot menu.
import { act, screen, within } from '@testing-library/react'

const DETAILS = 'View details for '

export const cards = (): HTMLElement[] => {
  const grid = screen.queryByRole('list', { name: 'Clips' })
  return grid ? [...grid.querySelectorAll<HTMLElement>(':scope > li')] : []
}
export const cardName = (card: HTMLElement): string =>
  within(card).getByRole('button', { name: /^View details for / }).getAttribute('aria-label')!.slice(DETAILS.length)
export const cardNames = () => cards().map(cardName)
export const findCard = (name: string) => cards().find(c => cardName(c) === name)
export const card = (name: string): HTMLElement => {
  const found = findCard(name)
  if (!found) throw new Error(`No card "${name}" among ${JSON.stringify(cardNames())}`)
  return found
}
export const detailsButton = (name: string) => within(card(name)).getByRole('button', { name: `View details for ${name}` })
export const openDialog = () => document.querySelector<HTMLDialogElement>('dialog[open]')

type User = { click: (el: Element) => Promise<void> }
const wait = () => act(async () => { await new Promise(r => setTimeout(r, 60)) })

/** "View details" on the card of this name. */
export async function openDetails(user: User, name: string): Promise<HTMLDialogElement> {
  await user.click(detailsButton(name))
  await wait()
  const d = openDialog()
  if (!d) throw new Error(`View details of "${name}" opened no dialog`)
  return d
}

export async function closeDetails(user: User) {
  const d = openDialog()
  if (!d) return
  await user.click(within(d).getByRole('button', { name: 'Close' }))
  await wait()
}

/** One action of a clip the way a person takes it: View details, press, close. */
export async function actOnClip(user: User, name: string, button: RegExp) {
  const d = await openDetails(user, name)
  await user.click(within(d).getByRole('button', { name: button }))
  await wait()
  const said = d.textContent ?? ''
  await closeDetails(user)
  return said
}

/** The three-dot menu inside an open box (a card or the dialog). */
export async function openMenu(user: User, box: HTMLElement) {
  await user.click(within(box).getByRole('button', { name: /^More actions for / }))
  return within(within(box).getByRole('menu'))
}
