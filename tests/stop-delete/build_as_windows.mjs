// Builds the app for update.test.mjs: on a Mac, with the update path of Windows.
//
//   node build_as_windows.mjs <empty folder for the build>     prints the path of the app
//
// It copies app/src-tauri and three things in the copy change; the repository stays as it is.
// 1. src/updates.rs: its `cfg(windows)` branches are compiled, its macOS branches are not. So the
//    code that runs after "Restart and Install" is the code a person on Windows runs.
// 2. tauri-plugin-updater: "install" does what the plugin's Windows code does, in the same order:
//    the app's on_before_exit hook, start the installer, std::process::exit(0). The installer is
//    the program in STOPTEST_INSTALLER; with none, "install" only returns (as on a Mac), so the app
//    restarts itself. The test package has no signature, so that check is off.
// 3. tauri-plugin-dialog: with STOPTEST_DIALOGS=<folder> the system's questions go to <folder>/asked
//    and the answer is the button named in <folder>/answer.
// The rest of the app (main.rs, how it stops its work) is the Mac's own: taskkill is not in this test.
// Each change must fit exactly; a new plugin version that looks different stops the build here.
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

export const FEED_PORT = 14393

function change(file, pairs) {
  let text = fs.readFileSync(file, 'utf8')
  for (const [from, to, times = 1] of pairs) {
    const n = text.split(from).length - 1
    if (n !== times) throw new Error(`${file}: expected ${times} of ${JSON.stringify(from.slice(0, 90))}, found ${n}`)
    text = text.replaceAll(from, to)
  }
  fs.writeFileSync(file, text)
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const out = path.resolve(process.argv[2] ?? (console.error('usage: build_as_windows.mjs <folder>'), process.exit(1)))
  const here = fileURLToPath(new URL('../../app/src-tauri/', import.meta.url))
  const crate = path.join(out, 'app/src-tauri')
  const target = process.env.CARGO_TARGET_DIR ?? path.join(out, 'target')
  fs.rmSync(path.join(out, 'app'), { recursive: true, force: true })
  fs.cpSync(here, crate, { recursive: true, filter: (f) => !/\/(target|resources)(\/|$)/.test(f) })
  for (const d of [out + '/app/dist', crate + '/resources']) fs.mkdirSync(d, { recursive: true })
  for (const f of [out + '/app/dist/index.html', crate + '/resources/.keep']) fs.writeFileSync(f, '')

  // the same versions of the plugins as the app's lock file
  const meta = JSON.parse(execFileSync('cargo', ['metadata', '--format-version', '1', '--locked'], { cwd: crate, encoding: 'utf8', maxBuffer: 1 << 28 }))
  const plugin = (name) => {
    const dir = path.join(out, 'app', name)
    fs.cpSync(path.dirname(meta.packages.find((p) => p.name === name).manifest_path), dir, { recursive: true })
    return dir
  }
  const updater = plugin('tauri-plugin-updater')
  const dialog = plugin('tauri-plugin-dialog')

  const updates = crate + '/src/updates.rs'
  let text = fs.readFileSync(updates, 'utf8')
  text = text.replaceAll('target_os = "windows"', 'windows')
  if (!/cfg!?\(windows\)/.test(text)) throw new Error('src/updates.rs has no Windows branch any more')
  text = text.replaceAll('not(windows)', 'any()').replaceAll('cfg!(windows)', 'true').replaceAll('cfg(windows)', 'cfg(all())')
    .replaceAll('not(target_os = "macos")', 'all()').replaceAll('cfg!(target_os = "macos")', 'false').replaceAll('cfg(target_os = "macos")', 'cfg(any())')
  fs.writeFileSync(updates, text)

  change(updater + '/src/updater.rs', [
    ['#[cfg(windows)]\n    on_before_exit: Option<OnBeforeExit>', 'on_before_exit: Option<OnBeforeExit>'],
    ['#[cfg(windows)]\n                on_before_exit: None', 'on_before_exit: None'],
    ['#[cfg(windows)]\n        {\n            self.context.on_before_exit.replace(', '{\n            self.context.on_before_exit.replace('],
    ['pub fn verify(&self, bytes: &[u8]) -> Result<()> {\n', 'pub fn verify(&self, bytes: &[u8]) -> Result<()> {\n        if !bytes.is_empty() { return Ok(()); }\n'],
    ['fn install_inner(&self, bytes: &[u8]) -> Result<()> {\n        use flate2::read::GzDecoder;', `fn install_inner(&self, bytes: &[u8]) -> Result<()> {
        if !bytes.is_empty() {
            let Some(installer) = std::env::var_os("STOPTEST_INSTALLER") else { return Ok(()) };
            if let Some(on_before_exit) = self.context.on_before_exit.as_ref() { on_before_exit(); }
            std::process::Command::new(installer).spawn()?;
            std::process::exit(0);
        }
        use flate2::read::GzDecoder;`]
  ])
  change(dialog + '/src/desktop.rs', [[
    '    let f = move |res: rfd::MessageDialogResult| callback(res.into());\n', `    if let Some(dir) = std::env::var_os("STOPTEST_DIALOGS").map(std::path::PathBuf::from) {
        let _ = std::fs::write(dir.join("asked"), format!("{}\\n{}\\n{:?}", dialog.title, dialog.message, dialog.buttons));
        std::thread::spawn(move || loop {
            if let Ok(answer) = std::fs::read_to_string(dir.join("answer")) {
                let _ = std::fs::remove_file(dir.join("answer"));
                return callback(MessageDialogResult::from(answer));
            }
            std::thread::sleep(std::time::Duration::from_millis(50));
        });
        return;
    }
    let f = move |res: rfd::MessageDialogResult| callback(res.into());
`]])
  fs.appendFileSync(crate + '/Cargo.toml', `\n[patch.crates-io]\ntauri-plugin-updater = { path = "../tauri-plugin-updater" }\ntauri-plugin-dialog = { path = "../tauri-plugin-dialog" }\n`)

  execFileSync('cargo', ['build'], {
    cwd: crate, stdio: ['ignore', 2, 2],
    env: {
      ...process.env, CARGO_TARGET_DIR: target, CARGO_PROFILE_DEV_DEBUG: '0', PUBLIK_UPDATE_ENDPOINT: `http://127.0.0.1:${FEED_PORT}/latest.json`,
      TAURI_CONFIG: JSON.stringify({ identifier: 'com.publikhq.publikclip.stoptest', build: { devUrl: 'http://localhost:14391' } })
    }
  })
  console.log(path.join(target, 'debug/publikclip-app'))
}
