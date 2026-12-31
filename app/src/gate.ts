// The gate window (gate.html): draws the screens of the publik module
// (src-tauri/src/publik.rs, through publik_gate.rs) and sends the button
// pressed back. It holds no state of its own: the Rust side says what to show.
import { invoke } from '@tauri-apps/api/core'
import { listen } from '@tauri-apps/api/event'
import { getCurrentWindow, LogicalSize } from '@tauri-apps/api/window'
import { opened, setupReport } from './report'

interface GateScreen {
  id: string
  title: string
  body: string
  note: string | null
  buttons: { id: string; label: string }[]
}

const titleEl = document.getElementById('title')!
const bodyEl = document.getElementById('body')!
const purposeEl = document.getElementById('sign-in-purpose')!
const noteEl = document.getElementById('note')!
const buttonsEl = document.getElementById('buttons')!

function render(screen: GateScreen) {
  document.title = `publikclip · ${screen.title}`
  titleEl.textContent = screen.title
  purposeEl.hidden = screen.id !== 'sign_in'
  bodyEl.hidden = screen.id === 'sign_in'
  bodyEl.textContent = screen.body
  noteEl.textContent = screen.note ?? ''
  buttonsEl.replaceChildren()
  screen.buttons.forEach((button, i) => {
    const el = document.createElement('button')
    el.type = 'button'
    el.textContent = button.label
    if (i > 0) el.className = 'secondary'
    el.addEventListener('click', () => {
      for (const b of buttonsEl.querySelectorAll('button')) b.disabled = true
      invoke('publik_gate_press', { id: button.id }).catch(() => {
        for (const b of buttonsEl.querySelectorAll('button')) b.disabled = false
      })
    })
    buttonsEl.appendChild(el)
  })
}

// "Report a Bug" is here too: a person who cannot sign in can report that. Its page needs more height than this window
// has (publik_gate.rs), so the window is taller while the page is open.
opened('sign-in')
setupReport({ bg: '#0f0e0c', surface: '#26221b', text: '#f3efe6', muted: '#cfc8ba', line: '#4a4538' })
let tall = false
new MutationObserver(() => {
  const open = document.querySelector('publik-report[page]') !== null
  if (open === tall) return
  tall = open
  const gate = getCurrentWindow()
  gate.setSize(new LogicalSize(480, open ? 600 : 340)).then(() => gate.center()).catch(() => {})
}).observe(document.body, { childList: true })

listen<GateScreen>('publik-gate-screen', (event) => render(event.payload)).catch(() => {})
invoke<GateScreen | null>('publik_gate_ready')
  .then((screen) => screen && render(screen))
  .catch(() => {})
