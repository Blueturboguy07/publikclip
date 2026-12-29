// Runs inside the app's own web view, before the page's code.
;(() => {
  // The step "Found a bug? Have an idea?" would lie over the page that a test presses.
  localStorage.setItem('publik-feedback-step', '1')
  const real = (...a) => window.__TAURI_INTERNALS__.invoke(...a)
  const calls = (window.__calls = [])
  const answers = (window.__answers = {})
  const events = (window.__events = [])
  window.__realInvoke = real
  window.__driverInvoke = async (cmd, args, options) => {
    const call = { cmd, args: args instanceof Uint8Array ? null : args, t0: Date.now(), t1: null, ok: null }
    if (!cmd.startsWith('plugin:event')) calls.push(call)
    try {
      const out = cmd in answers ? await answers[cmd](args) : await real(cmd, args, options)
      call.ok = true
      return out
    } catch (e) {
      call.ok = false
      call.error = String(e)
      throw e
    } finally {
      call.t1 = Date.now()
    }
  }
  const page = location.pathname.includes('gate') ? 'gate' : 'main'
  const hear = () =>
    real('plugin:event|listen', {
      event: 'pipeline-event',
      target: { kind: 'Any' },
      handler: window.__TAURI_INTERNALS__.transformCallback((e) => events.push({ t: Date.now(), ...e.payload }))
    })
  // what the person sees, without what is hidden
  window.__text = () => document.body.innerText
  window.__button = (label, root = document) => {
    const want = label instanceof RegExp ? label : new RegExp('^\\s*' + label.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '\\s*$', 'i')
    return [...root.querySelectorAll('button')].filter(
      (b) => (want.test(b.innerText) || want.test(b.getAttribute('aria-label') ?? '')) && b.getClientRects().length
    )
  }
  const loop = async () => {
    await hear()
    let done = ''
    for (;;) {
      try {
        const r = await fetch(`/__driver?page=${page}`, { method: 'POST', body: done })
        done = ''
        if (r.status !== 200) continue
        const { id, code } = await r.json()
        try {
          const value = await (0, eval)(code)
          done = JSON.stringify({ id, value: value === undefined ? null : value })
        } catch (e) {
          done = JSON.stringify({ id, error: String(e?.message ?? e) })
        }
      } catch {
        await new Promise((r) => setTimeout(r, 200))
      }
    }
  }
  loop()
})()
