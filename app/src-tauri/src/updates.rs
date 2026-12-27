//! Signed self-update (tauri-plugin-updater). Copied from GSpot (Blueturboguy07/gspot,
//! src-tauri/src/updates.rs); the publikclip changes are the values under "Per app", the menu
//! (publikclip has no tray), and messages to stderr (publikclip has no logger).
//! The checklist is in docs/updates.md.
//!
//! What it does
//! - Checks the feed 10 s after launch, then once a day while the app runs. The day is measured
//!   on the wall clock, so a Mac that slept through the day checks soon after it wakes.
//!   `PUBLIK_NO_AUTO_UPDATE=1` turns the automatic checks off (CI, managed machines).
//! - "Check for Updates…" runs the same check by hand: in the publikclip menu on macOS, in a Help
//!   menu on the main window on Windows (the sign-in window has no menu).
//! - The update is the whole app: on macOS the whole publikclip.app, on Windows the NSIS installer.
//!   Both carry resources/ (the bundled uv and the Python pipeline source), so the pipeline is
//!   replaced together with the app. The Python env in PUBLIKCLIP_HOME is not part of the update.
//! - Every package is checked against the public key in tauri.conf.json before it is used, and
//!   its signature must name the version the feed announces (`requireSignedVersion`).
//! - macOS: the new .app is downloaded, verified and swapped in place in the background. Then the
//!   app asks to restart. When this user cannot replace the app (installed by another user), the
//!   swap waits for "Install and Restart", because it then asks for an admin password.
//!   Windows: the installer is downloaded and verified in the background. Then the app asks, and
//!   "Restart and Install" runs the installer in passive mode (a progress bar, no questions): it
//!   closes the app, updates it and opens it again. Nothing restarts without a yes.
//! - A background check that fails writes to the log only. A manual check shows the error.
//!
//! Build-time override: `PUBLIK_UPDATE_ENDPOINT` (one URL or a comma-separated list, read with
//! `option_env!`) replaces the endpoints in tauri.conf.json, so a test build can use a test feed.
//!
//! Test hook: `PUBLIK_UPDATE_SELF_TEST=version|check|install` starts the app with no window and
//! no prompt, runs the same check/download/verify/install code, writes one JSON line to stdout
//! and appends it to the file named by `PUBLIK_UPDATE_SELF_TEST_OUT`, then exits.
//! Exit codes: 0 = done (installed, up to date, or version), 2 = the update failed or was refused.
//! `prompt` runs the background check as it is and leaves the restart question open (the test
//! looks at it and closes the app).

use serde_json::{json, Value};
use std::io::Write;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::{Duration, SystemTime};
use tauri::menu::{Menu, MenuItem};
use tauri::webview::{PageLoadEvent, PageLoadPayload};
use tauri::{AppHandle, Manager, Runtime, Webview};
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};
use tauri_plugin_updater::{Update, Updater, UpdaterExt};

use crate::publik_report;

/// The updater's messages. publikclip has no logger; stderr is where the CI proof reads them.
macro_rules! note {
    ($($arg:tt)*) => { eprintln!("publikclip updates: {}", format_args!($($arg)*)) };
}

// ---- Per app ----------------------------------------------------------------------------------
const APP_NAME: &str = "publikclip";
/// The window that gets the Windows "Help" menu (publik_gate.rs MAIN_LABEL).
const MAIN_WINDOW: &str = "main";
const MENU_ID: &str = "check-for-updates";
const MENU_TEXT: &str = "Check for Updates…";
/// Help menu (Windows): the app's page on publik, with its help and the problem report form
/// (blind test: the Help menu held only "Check for Updates…").
const HELP_ID: &str = "publikclip-help";
const HELP_TEXT: &str = "publikclip Help";
const HELP_URL: &str = "https://publikhq.com/publikclip";
const FIRST_CHECK_AFTER: Duration = Duration::from_secs(10);
const CHECK_EVERY: Duration = Duration::from_secs(24 * 60 * 60);
/// How often the background loop looks at the wall clock.
const TICK: Duration = Duration::from_secs(30 * 60);
// ------------------------------------------------------------------------------------------------

/// In each question whose yes ends the app: the person may have a run at work.
const STOPS_A_CUT: &str = "A cut that is running stops; you can continue it from its last finished step.";

const NO_AUTO_ENV: &str = "PUBLIK_NO_AUTO_UPDATE";
const SELF_TEST_ENV: &str = "PUBLIK_UPDATE_SELF_TEST";
const SELF_TEST_OUT_ENV: &str = "PUBLIK_UPDATE_SELF_TEST_OUT";
/// Set at build time only. A running app never reads its endpoint from the environment.
const ENDPOINT_OVERRIDE: Option<&str> = option_env!("PUBLIK_UPDATE_ENDPOINT");

/// An update that is downloaded and verified.
struct Ready {
    version: String,
    update: Update,
    /// The verified package while it is not installed yet: always on Windows (the installer runs
    /// on "Restart and Install"), and on macOS when this user cannot replace the app in place.
    /// None: installed in the background, a restart is all that is left.
    package: Option<Vec<u8>>,
}

static READY: Mutex<Option<Ready>> = Mutex::new(None);
static BUSY: AtomicBool = AtomicBool::new(false);
static ASKING: AtomicBool = AtomicBool::new(false);

enum Found {
    UpToDate(String),
    Ready(String),
}

/// The plugin the updater needs. Call on the Builder before `.setup`. The dialog plugin, which
/// the questions also use, is registered in main.rs already (a second registration fails).
pub fn plugins<R: Runtime>(builder: tauri::Builder<R>) -> tauri::Builder<R> {
    builder.plugin(tauri_plugin_updater::Builder::new().build())
}

/// "Check for Updates…" in the menu. macOS: in the app menu (Tauri's default menu bar), under
/// "About publikclip". Windows: the main window gets its menu in `on_page_load`. Call from `setup`.
/// A menu error never stops the app: the automatic checks work without the item.
pub fn install_menu(app: &AppHandle) {
    #[cfg(target_os = "macos")]
    {
        let with_item = || -> tauri::Result<()> {
            let menu = Menu::default(app)?;
            if let Some(app_menu) = menu.items()?.first().and_then(|i| i.as_submenu().cloned()) {
                let item = MenuItem::with_id(app, MENU_ID, MENU_TEXT, true, None::<&str>)?;
                app_menu.insert(&item, 1)?;
            }
            app.set_menu(menu).map(|_| ())
        };
        if let Err(e) = with_item() {
            note!("could not add {MENU_TEXT} to the menu: {e}");
        }
    }
    app.on_menu_event(|app, event| {
        if event.id() == MENU_ID {
            check_now(app);
        } else if event.id() == HELP_ID {
            use tauri_plugin_opener::OpenerExt;
            if let Err(e) = app.opener().open_url(HELP_URL, None::<&str>) {
                note!("could not open {HELP_URL}: {e}");
            }
        }
    });
}

/// Windows: gives the main window a Help menu with "Report a Bug" and "Check for Updates…" once its page loads.
/// The main window is made by the sign-in gate (publik_gate.rs), so this is the first moment
/// the updater sees it. Pass to `Builder::on_page_load`. macOS has the item in the app menu.
pub fn on_page_load<R: Runtime>(webview: &Webview<R>, payload: &PageLoadPayload<'_>) {
    if !cfg!(windows) || payload.event() != PageLoadEvent::Finished || webview.label() != MAIN_WINDOW {
        return;
    }
    let window = webview.window();
    if window.menu().is_some() {
        return;
    }
    let app = webview.app_handle();
    let menu = MenuItem::with_id(app, HELP_ID, HELP_TEXT, true, None::<&str>)
        .and_then(|help_item| {
            let report_item = MenuItem::with_id(app, publik_report::MENU_ID, "Report a Bug", true, None::<&str>)?;
            let item = MenuItem::with_id(app, MENU_ID, MENU_TEXT, true, None::<&str>)?;
            tauri::menu::Submenu::with_items(app, "Help", true, &[&help_item, &report_item, &item])
        })
        .and_then(|help| Menu::with_items(app, &[&help]));
    if let Err(e) = menu.and_then(|m| window.set_menu(m)) {
        note!("could not add the Help menu: {e}");
    }
}

/// Start the automatic checks: 10 s after launch, then once a day. Call from `setup`.
pub fn start(app: &AppHandle) {
    if std::env::var(NO_AUTO_ENV).is_ok_and(|v| !v.is_empty() && v != "0") {
        note!("automatic checks are off ({NO_AUTO_ENV})");
        return;
    }
    let app = app.clone();
    tauri::async_runtime::spawn(auto_checks(SystemTime::now, move || check(app.clone(), false)));
}

/// The schedule of the automatic checks: `run` once FIRST_CHECK_AFTER after the start, then
/// again when CHECK_EVERY has passed on the wall clock `now`, looked at every TICK. `now` is a
/// parameter only so that the unit test can move the wall clock (as in GSpot).
async fn auto_checks<F, Fut>(now: impl Fn() -> SystemTime, mut run: F)
where
    F: FnMut() -> Fut,
    Fut: std::future::Future<Output = ()>,
{
    tokio::time::sleep(FIRST_CHECK_AFTER).await;
    let mut last: Option<SystemTime> = None;
    loop {
        // A clock that moved back gives an error here; that counts as due.
        if last.map_or(true, |t| now().duration_since(t).map_or(true, |e| e >= CHECK_EVERY)) {
            last = Some(now());
            run().await;
        }
        tokio::time::sleep(TICK).await;
    }
}

/// "Check for Updates…": the same check, with its result shown.
pub fn check_now(app: &AppHandle) {
    // An update that is already downloaded (the person chose "Later") is offered again at once.
    let ready = READY.lock().unwrap().as_ref().map(|r| r.version.clone());
    if let Some(version) = ready {
        ask_to_restart(app, &version);
        return;
    }
    tauri::async_runtime::spawn(check(app.clone(), true));
}

async fn check(app: AppHandle, manual: bool) {
    if BUSY.swap(true, Ordering::SeqCst) {
        if manual {
            tell(&app, &format!("{APP_NAME} is already checking for updates."), false);
        }
        return;
    }
    let found = fetch(&app).await;
    BUSY.store(false, Ordering::SeqCst);
    match found {
        Ok(Found::Ready(version)) => {
            note!("{APP_NAME} {version} is ready");
            ask_to_restart(&app, &version);
        }
        Ok(Found::UpToDate(current)) => {
            note!("{current} is the latest version");
            if manual {
                tell(&app, &format!("{APP_NAME} {current} is the latest version."), false);
            }
        }
        Err(e) => {
            note!("the check failed: {e}");
            if manual {
                tell(&app, &format!("{APP_NAME} could not check for updates.\n\n{}", plain_error(&e)), true);
            }
        }
    }
}

/// The updater, with the build-time endpoint override applied.
fn updater(app: &AppHandle) -> Result<Updater, String> {
    let mut builder = app.updater_builder();
    if let Some(list) = ENDPOINT_OVERRIDE.map(str::trim).filter(|s| !s.is_empty()) {
        let urls = list
            .split(',')
            .map(|u| tauri::Url::parse(u.trim()).map_err(|e| format!("PUBLIK_UPDATE_ENDPOINT {u}: {e}")))
            .collect::<Result<Vec<_>, _>>()?;
        builder = builder.endpoints(urls).map_err(|e| e.to_string())?;
    }
    builder.build().map_err(|e| e.to_string())
}

/// Check, download and verify; on macOS also install when this user can replace the app. The one
/// code path behind the automatic check, the menu item and the self-test.
async fn fetch(app: &AppHandle) -> Result<Found, String> {
    let Some(update) = updater(app)?.check().await.map_err(|e| e.to_string())? else {
        return Ok(Found::UpToDate(app.package_info().version.to_string()));
    };
    let version = update.version.clone();
    if READY.lock().unwrap().as_ref().is_some_and(|r| r.version == version) {
        return Ok(Found::Ready(version));
    }
    // `download` verifies the signature (and the signed version) before it returns the bytes.
    let bytes = update.download(|_, _| {}, || {}).await.map_err(|e| e.to_string())?;
    #[cfg(target_os = "macos")]
    let package = if can_replace_in_place() {
        // Verifies again, then swaps the new bundle in place. The running app is not touched.
        update.install(&bytes).map_err(|e| e.to_string())?;
        None
    } else {
        Some(bytes)
    };
    #[cfg(not(target_os = "macos"))]
    let package = Some(bytes);
    *READY.lock().unwrap() = Some(Ready { version: version.clone(), update, package });
    Ok(Found::Ready(version))
}

/// macOS: true when this user can swap the app bundle without an admin password (write access
/// to the bundle and to its folder). Otherwise the plugin would ask for one, which must not
/// happen in a background check.
#[cfg(target_os = "macos")]
fn can_replace_in_place() -> bool {
    use std::os::raw::{c_char, c_int};
    use std::os::unix::ffi::OsStrExt;
    extern "C" {
        fn access(path: *const c_char, mode: c_int) -> c_int;
    }
    const W_OK: c_int = 2;
    let writable = |p: &std::path::Path| {
        std::ffi::CString::new(p.as_os_str().as_bytes()).is_ok_and(|c| unsafe { access(c.as_ptr(), W_OK) } == 0)
    };
    // .../publikclip.app/Contents/MacOS/<binary>
    let Ok(exe) = std::env::current_exe() else { return false };
    match exe.ancestors().nth(3) {
        Some(bundle) if bundle.extension().is_some_and(|e| e == "app") => writable(bundle) && bundle.parent().is_some_and(writable),
        _ => false,
    }
}

fn pending_install() -> bool {
    READY.lock().unwrap().as_ref().is_some_and(|r| r.package.is_some())
}

fn ask_to_restart(app: &AppHandle, version: &str) {
    if ASKING.swap(true, Ordering::SeqCst) {
        return;
    }
    // macOS: from the disk image or a translocated copy the app cannot be replaced (Read-only
    // file system, os error 30). Say so, and offer the move instead of a failing install.
    #[cfg(target_os = "macos")]
    {
        if crate::move_app::read_only_here() {
            ask_to_move(app, version);
            return;
        }
    }
    let (message, yes) = if cfg!(windows) {
        (format!("{APP_NAME} {version} is ready. {APP_NAME} closes, installs it and opens again."), "Restart and Install")
    } else if pending_install() {
        (format!("{APP_NAME} {version} is ready. {APP_NAME} installs it and restarts. macOS may ask for an administrator password."), "Install and Restart")
    } else {
        (format!("{APP_NAME} {version} is installed. Restart {APP_NAME} to use it."), "Restart")
    };
    let handle = app.clone();
    app.dialog()
        .message(format!("{message} {STOPS_A_CUT}"))
        .title(format!("{APP_NAME} update"))
        .kind(MessageDialogKind::Info)
        .buttons(MessageDialogButtons::OkCancelCustom(yes.into(), "Later".into()))
        .show(move |restart| {
            ASKING.store(false, Ordering::SeqCst);
            if restart {
                if let Err(e) = restart_into_update(&handle) {
                    note!("{e}");
                    tell(&handle, &format!("{APP_NAME} could not install the update.\n\n{}", plain_error(&e)), true);
                }
            }
        });
}

/// macOS: the update is ready, but the app runs from a read-only place. Offer the move.
#[cfg(target_os = "macos")]
fn ask_to_move(app: &AppHandle, version: &str) {
    let handle = app.clone();
    app.dialog()
        .message(format!("{APP_NAME} {version} is ready. {} {STOPS_A_CUT}", cannot_update_here()))
        .title(format!("{APP_NAME} update"))
        .kind(MessageDialogKind::Info)
        .buttons(MessageDialogButtons::OkCancelCustom("Move to Applications".into(), "Later".into()))
        .show(move |yes| {
            ASKING.store(false, Ordering::SeqCst);
            if yes {
                crate::move_app::move_and_relaunch(&handle);
            }
        });
}

/// Installs a package that is not installed yet, then restarts into the new version.
/// Windows: the installer closes and reopens the app, so this does not return on success. It ends
/// the process with no Exit event, and it replaces uv.exe, so the work the app started ends first.
fn restart_into_update(app: &AppHandle) -> Result<(), String> {
    crate::stop_pipelines(|_| true)?;
    if pending_install() {
        install_pending(app)?;
    }
    app.restart();
}

/// Installs the downloaded package. Windows: runs the installer on the main thread (as in GSpot,
/// where that lets the tray icon go first); the process then exits, so this returns only on an error.
fn install_pending(app: &AppHandle) -> Result<(), String> {
    let Some(Ready { update, package: Some(bytes), .. }) = READY.lock().unwrap().take() else {
        return Err("no update is ready".into());
    };
    #[cfg(windows)]
    {
        let (tx, rx) = std::sync::mpsc::channel();
        app.run_on_main_thread(move || {
            let _ = tx.send(update.install(&bytes).map_err(|e| e.to_string()));
        })
        .map_err(|e| e.to_string())?;
        rx.recv().map_err(|e| e.to_string())?
    }
    #[cfg(not(windows))]
    {
        let _ = app;
        update.install(&bytes).map_err(|e| e.to_string())
    }
}

/// "Read-only file system (os error 30)" in plain words: the app runs from a place that cannot
/// be written (the disk image, or a downloaded copy macOS runs translocated).
fn plain_error(e: &str) -> String {
    if e.contains("os error 30") || e.contains("Read-only file system") {
        cannot_update_here()
    } else {
        e.to_string()
    }
}

fn cannot_update_here() -> String {
    #[cfg(target_os = "macos")]
    let place = crate::move_app::current_place().map(|p| p.words()).unwrap_or_else(|| "this folder".into());
    #[cfg(not(target_os = "macos"))]
    let place = String::from("this folder");
    format!(
        "{APP_NAME} cannot update itself while it runs from {place}. Move {APP_NAME} to the Applications folder, \
         open it from there, and choose Check for Updates… again."
    )
}

fn tell(app: &AppHandle, message: &str, error: bool) {
    app.dialog()
        .message(message)
        .title(format!("{APP_NAME} update"))
        .kind(if error { MessageDialogKind::Error } else { MessageDialogKind::Info })
        .show(|_| {});
}

/// The self-test mode, when `PUBLIK_UPDATE_SELF_TEST` is set.
pub fn self_test_mode() -> Option<String> {
    std::env::var(SELF_TEST_ENV).ok().filter(|m| !m.is_empty())
}

/// Runs the self-test instead of the app: no window and no prompt (except in `prompt` mode),
/// one JSON report, then exit.
pub fn run_self_test(app: &AppHandle, mode: String) {
    #[cfg(target_os = "macos")]
    let _ = app.set_activation_policy(tauri::ActivationPolicy::Accessory);
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        let mut report = json!({
            "self_test": mode,
            "version": app.package_info().version.to_string(),
            "pid": std::process::id(),
            "exe": std::env::current_exe().map(|p| p.display().to_string()).unwrap_or_default(),
            "endpoint_override": ENDPOINT_OVERRIDE.is_some(),
        });
        #[cfg(target_os = "macos")]
        {
            report["in_place"] = can_replace_in_place().into();
        }
        let code = match mode.as_str() {
            "version" => {
                report["result"] = "version".into();
                0
            }
            "check" => match updater(&app) {
                Err(e) => fail(&mut report, e),
                Ok(u) => match u.check().await {
                    Ok(Some(update)) => {
                        report["result"] = "available".into();
                        report["new_version"] = update.version.into();
                        0
                    }
                    Ok(None) => {
                        report["result"] = "none".into();
                        0
                    }
                    Err(e) => fail(&mut report, e.to_string()),
                },
            },
            "prompt" => match fetch(&app).await {
                Ok(Found::Ready(version)) => {
                    report["result"] = "asking".into();
                    report["new_version"] = version.clone().into();
                    report["install_waits_for_yes"] = pending_install().into();
                    emit(&report);
                    ask_to_restart(&app, &version);
                    return;
                }
                Ok(Found::UpToDate(_)) => {
                    report["result"] = "none".into();
                    0
                }
                Err(e) => fail(&mut report, e),
            },
            "install" => match fetch(&app).await {
                Ok(Found::UpToDate(_)) => {
                    report["result"] = "none".into();
                    0
                }
                Ok(Found::Ready(version)) => {
                    report["new_version"] = version.into();
                    install_without_prompt(&app, &mut report)
                }
                Err(e) => fail(&mut report, e),
            },
            other => fail(&mut report, format!("unknown mode {other:?} (version, check, install, prompt)")),
        };
        emit(&report);
        app.exit(code);
    });
}

/// The "yes" branch of the prompt, without the prompt and without the restart.
fn install_without_prompt(app: &AppHandle, report: &mut Value) -> i32 {
    if pending_install() {
        if cfg!(windows) {
            // Written first: on success the installer takes over and this process exits.
            report["result"] = "installing".into();
            emit(report);
        }
        if let Err(e) = install_pending(app) {
            return fail(report, e);
        }
    }
    report["result"] = "installed".into();
    0
}

fn fail(report: &mut Value, error: String) -> i32 {
    report["result"] = "error".into();
    report["error"] = error.into();
    2
}

fn emit(report: &Value) {
    let line = report.to_string();
    let _ = writeln!(std::io::stdout(), "{line}");
    if let Some(path) = std::env::var_os(SELF_TEST_OUT_ENV) {
        if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(path) {
            let _ = writeln!(f, "{line}");
        }
    }
}

#[cfg(test)]
mod tests {
    use serde_json::Value;

    /// The shipped config: the real feed over https, the key, the strict checks. Test builds
    /// change these with `--config` and PUBLIK_UPDATE_ENDPOINT, never in tauri.conf.json.
    #[test]
    fn a_read_only_error_is_said_in_plain_words() {
        let e = super::plain_error("failed to install: Read-only file system (os error 30)");
        assert!(e.contains("cannot update itself while it runs from"), "{e}");
        assert!(e.contains("Move publikclip to the Applications folder"), "{e}");
        assert!(!e.contains("os error"), "{e}");
        assert_eq!(super::plain_error("timed out"), "timed out");
    }

    #[test]
    fn the_shipped_config_points_at_the_publik_feed_with_strict_checks() {
        let conf: Value = serde_json::from_str(include_str!("../tauri.conf.json")).unwrap();
        let updater = &conf["plugins"]["updater"];
        let endpoints = updater["endpoints"].as_array().unwrap();
        assert!(!endpoints.is_empty());
        for e in endpoints {
            assert!(e.as_str().unwrap().starts_with("https://publikhq.com/api/updates/"), "{e}");
        }
        assert_eq!(updater["requireSignedVersion"], true);
        assert!(updater.get("dangerousInsecureTransportProtocol").is_none());
        assert!(updater.get("allowDowngrades").is_none());
        // Off here on purpose (GSpot has it on): a build from source (README, bugfix-lab) has no
        // update key, and `tauri build` fails without one when it is on. The release builds turn
        // it on with --config (release.yml, publik-build.yml); macOS packs with updater-pack-macos.sh.
        assert_ne!(conf["bundle"]["createUpdaterArtifacts"], true);
        assert_eq!(conf["plugins"]["updater"]["windows"]["installMode"], "passive");
        // base64 of "untrusted comment: minisign public key:", as `tauri signer generate` writes it.
        assert!(updater["pubkey"].as_str().unwrap().starts_with("dW50cnVzdGVkIGNvbW1lbnQ6IG1pbmlzaWduIHB1YmxpYyBrZXk6"));
    }

    /// The daily check, with fake timers: tokio's paused clock runs the sleeps of `auto_checks`
    /// (the code `start` runs), and the fake wall clock follows it plus a jump the test sets.
    #[test]
    fn the_automatic_check_runs_after_10_s_and_then_once_a_day() {
        use super::{auto_checks, CHECK_EVERY, FIRST_CHECK_AFTER, TICK};
        use std::sync::{Arc, Mutex};
        use std::time::{Duration, SystemTime};

        assert_eq!(FIRST_CHECK_AFTER, Duration::from_secs(10));
        assert_eq!(CHECK_EVERY, Duration::from_secs(24 * 60 * 60));
        let rt = tokio::runtime::Builder::new_current_thread().enable_time().start_paused(true).build().unwrap();
        rt.block_on(async {
            let start = tokio::time::Instant::now();
            let wall_at_start = SystemTime::UNIX_EPOCH + Duration::from_secs(1_800_000_000);
            let jump = Arc::new(Mutex::new(Duration::ZERO));
            let fired = Arc::new(Mutex::new(Vec::<u64>::new()));
            let (j, f) = (jump.clone(), fired.clone());
            let now = move || wall_at_start + start.elapsed() + *j.lock().unwrap();
            let schedule = tokio::spawn(auto_checks(now, move || {
                let f = f.clone();
                async move { f.lock().unwrap().push(start.elapsed().as_secs()) }
            }));
            let checks = || fired.lock().unwrap().clone();
            let day = CHECK_EVERY.as_secs();

            tokio::time::sleep(Duration::from_secs(9)).await;
            assert_eq!(checks(), Vec::<u64>::new(), "no check in the first 10 s");
            tokio::time::sleep(Duration::from_secs(2)).await;
            assert_eq!(checks(), vec![10], "the first check 10 s after the start");

            tokio::time::sleep(CHECK_EVERY - TICK).await;
            assert_eq!(checks(), vec![10], "no second check before a day has passed");
            tokio::time::sleep(TICK).await;
            assert_eq!(checks(), vec![10, 10 + day], "the second check a day after the first");
            tokio::time::sleep(CHECK_EVERY).await;
            assert_eq!(checks(), vec![10, 10 + day, 10 + 2 * day], "and then once a day");

            // A Mac that slept: the wall clock moves on 25 h while the app's timers do not.
            // The next look at the clock (one TICK later) finds the day over and checks.
            *jump.lock().unwrap() += Duration::from_secs(25 * 60 * 60);
            tokio::time::sleep(TICK).await;
            let tick = TICK.as_secs();
            assert_eq!(checks(), vec![10, 10 + day, 10 + 2 * day, 10 + 2 * day + tick], "a check soon after the wake");

            schedule.abort();
        });
    }
}
