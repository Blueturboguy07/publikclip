// "Report a Bug" in the windows of publikclip. publik-report.js draws the button and the page; the call to publik is
// in Rust (src-tauri/src/publik_report.rs). The page sends only what it shows, so nothing here may give it a title, a
// file name or a link of the person's video: pages have fixed names, and of an error only its type goes in.
import './publik-report.js'
import { invoke } from '@tauri-apps/api/core'
import { listen } from '@tauri-apps/api/event'
import { errorLine } from './runhelp'

const pages: string[] = []

/** A page that the person opened, by its fixed name. */
export const opened = (page: string) => void pages.push(page)

/** An error that the app shows: what the app tried, and the type of the error. */
export const noteError = (what: string, error: unknown) => PublikReport.note(errorLine(what, String(error)))

type Info = { version: string; os: string | null; draft: { text: string; email: string } }

/** The round button at the top right of this window, and the page. */
export function setupReport(colors: PublikReportColors) {
  const send = (report: PublikReportData) => invoke<PublikReportAnswer>('publik_report', { report })
  const openIfAsked = () =>
    invoke<boolean>('publik_report_asked')
      .then((asked) => asked && PublikReport.openReport())
      .catch(() => {})
  PublikReport.mount({ app: 'publikclip', colors, pages, signedIn: true, send })
  invoke<Info>('publik_report_info')
    .then(({ version, os, draft }) => {
      // The module takes a kept text only from this bridge (in Electron the main process makes it). Rust holds it
      // here, because the sign-in window goes away after the sign-in.
      const keep = (draft: Info['draft']) => void invoke('publik_report_keep', draft).catch(() => {})
      Object.assign(globalThis, { publikReportBridge: { info: { draft }, send, keep, onOpen: () => {} } })
      PublikReport.mount({ target: null, version, os: os ?? undefined })
    })
    .catch(() => {})
    .then(() => listen('publik-report-open', openIfAsked))
    .then(openIfAsked, () => {}) // a menu can ask before this window listens
}
