// publikclip desktop shell. The pipeline is a Python sidecar speaking JSONL
// on stdout (`publikclip --jsonl ...`); this shell spawns it, forwards every
// event to the frontend, and exposes small filesystem/settings commands.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::fs;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tauri::{AppHandle, Emitter, Manager};

mod move_app;
mod publik;
#[cfg(target_os = "macos")]
mod publik_dock;
mod publik_gate;
mod publik_report;
mod update;
mod updates;
mod bot;
mod chat_setup;

pub(crate) fn home_dir() -> PathBuf {
    if let Ok(custom) = std::env::var("PUBLIKCLIP_HOME") {
        return PathBuf::from(custom);
    }
    dirs_home().join(".publikclip")
}

pub(crate) fn dirs_home() -> PathBuf {
    // HOME on Unix; Windows services and some launch paths only set USERPROFILE.
    std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("/"))
}

/// Where uv is allowed to create the pipeline's virtualenv.
///
/// A packaged build must never let uv create `.venv` next to the bundled
/// pipeline source: on macOS that path is `publikclip.app/Contents/Resources`,
/// inside the signed bundle, and the first write there invalidates the code
/// signature — Gatekeeper then refuses to launch an app that opened fine a
/// moment earlier. (Windows survives it today only because NSIS installs
/// under LOCALAPPDATA, which happens to be writable.) Point uv at
/// PUBLIKCLIP_HOME instead, where every other piece of mutable state already
/// lives, so the bundle stays byte-identical to what was notarized.
///
/// Dev builds keep using the repo's own pipeline/.venv.
fn uv_project_environment() -> Option<PathBuf> {
    if cfg!(debug_assertions) {
        None
    } else {
        Some(home_dir().join("env"))
    }
}

/// Command that never flashes a console window on Windows (CREATE_NO_WINDOW).
/// Every pipeline/tool spawn goes through this — a GUI app popping cmd.exe
/// windows for each sidecar call reads as malware to most people.
pub(crate) fn quiet_command(program: &str) -> Command {
    #[allow(unused_mut)]
    let mut cmd = Command::new(program);
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    // Set here rather than at each uv call site: there are six of them, and a
    // site that forgets it silently writes into the app bundle. Harmless on
    // the one spawn that isn't uv (curl).
    if let Some(env_dir) = uv_project_environment() {
        cmd.env("UV_PROJECT_ENVIRONMENT", env_dir);
        // Same reason for Python's bytecode: without this, __pycache__
        // folders appear inside the bundled pipeline (the .app bundle on a
        // Mac, the install folder on Windows) and stay after an uninstall.
        cmd.env("PYTHONPYCACHEPREFIX", home_dir().join("pycache"));
    }
    // The sidecar runs `uv sync` itself on first launch. A desktop launch
    // gives us a bare PATH with no uv on it, so tell the sidecar which uv to
    // use instead of letting it look one up by name.
    if !cfg!(debug_assertions) {
        cmd.env("PUBLIKCLIP_UV", packaged_uv());
    }
    // Python on Windows defaults to the ANSI code page for every text file
    // and pipe. The pipeline names its encodings now (0.2.6), but this keeps
    // every library it drives (yt-dlp titles, whisperX output) on UTF-8 too.
    cmd.env("PYTHONUTF8", "1");
    // "My own Claude Code": a GUI app's PATH does not have the usual install place.
    if std::env::var_os("PUBLIKCLIP_CLAUDE_BIN").is_none() {
        if let Some(claude) = bot::find_program("claude") {
            cmd.env("PUBLIKCLIP_CLAUDE_BIN", claude);
        }
    }
    cmd
}

fn read_json(path: &std::path::Path) -> Value {
    fs::read_to_string(path)
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .filter(|v| v.is_object())
        .unwrap_or_else(|| json!({}))
}

/// ~/.publikclip/secrets.json: the person's own keys (Gemini, Pexels, Freesound,
/// Jamendo). The publik key is not here: the publik module keeps it in the publik
/// credential file (src/publik.rs credential_path()).
pub(crate) fn read_secrets() -> Value {
    read_json(&home_dir().join("secrets.json"))
}

/// Write the whole secrets object and chmod 600 — the one write path every
/// own key goes through.
pub(crate) fn write_secrets_at(path: &std::path::Path, current: &Value) -> Result<(), String> {
    if let Some(dir) = path.parent() {
        fs::create_dir_all(dir).map_err(|e| e.to_string())?;
    }
    fs::write(path, serde_json::to_string_pretty(current).unwrap()).map_err(|e| e.to_string())?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o600));
    }
    Ok(())
}

/// Merge one top-level field into secrets.json, keeping every other key.
pub(crate) fn merge_secret(field: &str, value: Value) -> Result<(), String> {
    let mut current = read_secrets();
    current[field] = value;
    write_secrets_at(&home_dir().join("secrets.json"), &current)
}

/// A checkpoint as text. Jobs written by publikclip 0.2.5 and earlier on
/// Windows are in the ANSI code page (Python's default there), so a summary
/// with an em-dash made `read_to_string` reject the whole stage and the
/// review bay showed 12 scored cards with no video (Oct 2 2026 report).
/// Invalid bytes become U+FFFD; the JSON around them is ASCII and survives.
fn read_text_lossy(path: &std::path::Path) -> Option<String> {
    fs::read(path).ok().map(|bytes| String::from_utf8_lossy(&bytes).into_owned())
}

/// The `resources` dir of a packaged build. macOS keeps it in the .app's
/// Resources dir; Windows (NSIS) lands it next to the exe.
fn packaged_resources() -> PathBuf {
    let exe_dir = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.to_path_buf()))
        .unwrap_or_else(|| PathBuf::from("."));
    if cfg!(target_os = "macos") {
        exe_dir.join("../Resources/resources")
    } else {
        exe_dir.join("resources")
    }
}

/// The uv binary shipped inside a packaged build.
fn packaged_uv() -> PathBuf {
    packaged_resources().join(if cfg!(target_os = "windows") { "bin/uv.exe" } else { "bin/uv" })
}

/// Where the Python pipeline lives and how to invoke it.
/// Dev builds call `uv run` against the repo's pipeline/ directory. Packaged
/// builds invoke the bundled python env (M6); resolution stays in one place.
fn pipeline_invocation() -> (String, Vec<String>) {
    if cfg!(debug_assertions) {
        let pipeline_dir: PathBuf = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../pipeline")
            .canonicalize()
            .unwrap_or_else(|_| PathBuf::from("../pipeline"));
        (
            "uv".to_string(),
            vec![
                "--directory".to_string(),
                pipeline_dir.to_string_lossy().to_string(),
                "run".to_string(),
                "publikclip".to_string(),
            ],
        )
    } else {
        // Packaged: bundled uv + pipeline source under the platform's
        // resource layout — macOS keeps them in the .app's Resources dir,
        // Windows (NSIS) lands them in resources\ next to the exe. The venv
        // bootstraps into PUBLIKCLIP_HOME on first run (uv handles Python
        // 3.12 download + deps; the onboarding screen owns expectations).
        let resources = packaged_resources();
        (
            packaged_uv().to_string_lossy().to_string(),
            vec![
                "--directory".to_string(),
                resources.join("pipeline").to_string_lossy().to_string(),
                "run".to_string(),
                // Never re-resolve: re-locking would rewrite uv.lock inside
                // the bundle, which is the same signature-breaking write that
                // uv_project_environment() exists to prevent. The bundle ships
                // a lock that matches the pyproject.toml beside it.
                "--frozen".to_string(),
                "publikclip".to_string(),
            ],
        )
    }
}

#[tauri::command]
fn run_job(
    app: AppHandle,
    source: String,
    llm: Option<String>,
    captions: Option<String>,
    profile: Option<String>,
) -> Result<(), String> {
    start_run_job(app, source, llm, captions, None, profile)
}

/// The one place a `publikclip run` job is started: Studio's run_job, the
/// research queue (`--moment-hints`), and campaign quick-clip all come here.
/// Defaults to `--profile autoclip` (house style) unless caller passes `"default"`.
fn start_run_job(
    app: AppHandle,
    source: String,
    llm: Option<String>,
    captions: Option<String>,
    moment_hints: Option<String>,
    profile: Option<String>,
) -> Result<(), String> {
    publik_gate::require_provider(llm.as_deref())?;
    let mut args = vec!["run".to_string(), source];
    let chosen_profile = profile
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("autoclip");
    args.extend(["--profile".to_string(), chosen_profile.to_string()]);
    if chosen_profile == "autoclip" {
        args.push("--headline-optional".to_string());
    }
    if let Some(mode) = llm {
        args.extend(["--llm".to_string(), mode]);
    }
    if let Some(preset) = captions.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        args.extend(["--captions".to_string(), preset.to_string()]);
    }
    if let Some(hints) = moment_hints {
        args.extend(["--moment-hints".to_string(), hints]);
    }
    start_pipeline(app, args, true, None);
    Ok(())
}

#[tauri::command]
fn resume_job(
    app: AppHandle,
    job_id: String,
    llm: Option<String>,
    captions: Option<String>,
    camera: Option<String>,
) -> Result<(), String> {
    publik_gate::require_provider(llm.as_deref())?;
    let mut args = vec!["resume".to_string(), job_id.clone()];
    if let Some(mode) = llm {
        args.extend(["--llm".to_string(), mode]);
    }
    if let Some(preset) = captions {
        args.extend(["--captions".to_string(), preset]);
    }
    if let Some(cam) = camera {
        args.extend(["--camera".to_string(), cam]);
    }
    start_pipeline(app, args, true, Some(job_id));
    Ok(())
}

/// A pipeline process this app started that is still running.
struct Running {
    pid: u32,
    /// A run or a resume, which Cancel stops (not a clip edit or a download).
    is_run: bool,
    /// The job it works on; a new run learns it from the pipeline's `job` event.
    job: Option<String>,
    /// The person asked for the stop, so its end is no error.
    stopped: bool,
}

/// Quit asks first while one runs (blind test: Quit during a run, and during a restyle,
/// closed the app with no word), and a confirmed quit stops them.
static RUNNING: Mutex<Vec<Running>> = Mutex::new(Vec::new());
/// Set by `quit_now` after the person said yes, so the next exit request goes through.
static QUIT_CONFIRMED: AtomicBool = AtomicBool::new(false);
/// Set by `quit_now` when the person chose to stop the local posting bot on quit.
static QUIT_STOP_BOT: AtomicBool = AtomicBool::new(false);
const CONFIRM_QUIT_EVENT: &str = "confirm-quit";

fn pipeline_running() -> bool {
    !RUNNING.lock().map(|v| v.is_empty()).unwrap_or(true)
}

/// Stop the pipelines `which` picks together with every program they started (ffmpeg, yt-dlp),
/// and return when they are gone. A stopped job resumes from its last finished step.
pub(crate) fn stop_pipelines(which: impl Fn(&Running) -> bool) -> Result<(), String> {
    let mut pids = vec![];
    if let Ok(mut running) = RUNNING.lock() {
        for r in running.iter_mut().filter(|r| which(r)) {
            r.stopped = true;
            pids.push(r.pid);
        }
    }
    if pids.is_empty() {
        return Ok(());
    }
    if cfg!(windows) {
        for pid in &pids {
            let _ = quiet_command("taskkill").args(["/PID", &pid.to_string(), "/T", "/F"]).output();
        }
    }
    // Each pipeline leads its own process group on a Mac. True when the signal found somebody.
    let signal = |name: &str| {
        pids.iter().fold(false, |found, pid| {
            let kill = quiet_command("/bin/kill").args([name, "--", &format!("-{pid}")]).output();
            found | kill.is_ok_and(|k| k.status.success())
        })
    };
    if !cfg!(windows) {
        // Ask first: yt-dlp then removes its temporary files.
        signal("-TERM");
        std::thread::sleep(Duration::from_millis(500));
    }
    let start = Instant::now();
    while start.elapsed() < Duration::from_secs(10) {
        // One kill misses a process that is born in the same moment. That one works on and keeps
        // the pipeline's output open, so kill again until the group has nobody.
        let left = !cfg!(windows) && signal("-KILL");
        if !left && !RUNNING.lock().map(|v| v.iter().any(|r| pids.contains(&r.pid))).unwrap_or(false) {
            return Ok(());
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    Err("The run did not stop. Try again, or restart this computer.".into())
}

/// Cancel: stop the run that works now, at any step.
#[tauri::command]
async fn cancel_run() -> Result<(), String> {
    stop_pipelines(|r| r.is_run)
}

/// Delete one session: its folder in jobs/, after everything that works on it is stopped. The
/// page asks first. The person's own video and the clips saved to Downloads are outside it.
#[tauri::command]
async fn delete_job(job_id: String) -> Result<(), String> {
    let dir = job_dir(&home_dir().join("jobs"), &job_id)?;
    stop_pipelines(|r| r.job.as_deref() == Some(&job_id))?;
    // Windows lets go of the files of a stopped process a moment after its end.
    let mut tries = 0;
    while let Err(err) = fs::remove_dir_all(&dir) {
        tries += 1;
        if tries == 20 {
            return Err(format!("Could not delete the session: {err}"));
        }
        std::thread::sleep(Duration::from_millis(250));
    }
    Ok(())
}

/// The folder of a job: a real folder directly in `jobs`, never a link or a path that leads
/// anywhere else.
fn job_dir(jobs: &Path, job_id: &str) -> Result<PathBuf, String> {
    let dir = jobs.join(job_id);
    let is_name = Path::new(job_id).file_name().is_some_and(|name| name == job_id);
    if is_name && fs::symlink_metadata(&dir).is_ok_and(|m| m.is_dir()) {
        Ok(dir)
    } else {
        Err(format!("no session {job_id}"))
    }
}

/// Whether to stop an exit or a window close and ask first.
fn should_ask_before_quit(running: bool, confirmed: bool) -> bool {
    running && !confirmed
}

/// The same for this moment.
fn must_ask_before_quit() -> bool {
    should_ask_before_quit(
        pipeline_running() || bot::local_bot_running(),
        QUIT_CONFIRMED.load(Ordering::SeqCst),
    )
}

/// macOS puts every quit (the menu, Cmd-Q, the Dock, a log out) to the app's delegate. tao's
/// delegate has no answer to it, so the app ended at once and Tauri sent no ExitRequested.
#[cfg(target_os = "macos")]
fn ask_when_macos_quits(app: &AppHandle) {
    use objc2::runtime::{AnyObject, Imp, Sel};
    use objc2::{class, ffi, msg_send, sel};

    static APP: std::sync::OnceLock<AppHandle> = std::sync::OnceLock::new();
    const TERMINATE_CANCEL: usize = 0;
    const TERMINATE_NOW: usize = 1;

    extern "C-unwind" fn should_terminate(_: &AnyObject, _: Sel, _: *mut AnyObject) -> usize {
        match APP.get() {
            Some(app) if must_ask_before_quit() => {
                ask_before_quit(app);
                TERMINATE_CANCEL
            }
            _ => TERMINATE_NOW,
        }
    }

    let _ = APP.set(app.clone());
    // SAFETY: setup runs on the main thread, after tao gave the app its delegate. The function
    // has the shape AppKit calls: NSApplicationTerminateReply (NSUInteger), self, selector, sender.
    unsafe {
        let ns_app: *mut AnyObject = msg_send![class!(NSApplication), sharedApplication];
        let delegate: Option<&AnyObject> = msg_send![ns_app, delegate];
        if let Some(delegate) = delegate {
            let answer: extern "C-unwind" fn(&AnyObject, Sel, *mut AnyObject) -> usize = should_terminate;
            ffi::class_addMethod(
                std::ptr::from_ref(delegate.class()).cast_mut(),
                sel!(applicationShouldTerminate:),
                std::mem::transmute::<_, Imp>(answer),
                c"Q@:@".as_ptr(),
            );
        }
    }
}

/// The person said "Quit" in the question the main window showed.
#[tauri::command]
fn quit_now(app: AppHandle, stop_bot: Option<bool>) {
    QUIT_STOP_BOT.store(stop_bot.unwrap_or(false), Ordering::SeqCst);
    QUIT_CONFIRMED.store(true, Ordering::SeqCst);
    app.exit(0);
}

/// Start `publikclip --jsonl <args>` and stream its events to the page, each with `run`: true for
/// a run or a resume, false for a clip edit or a download beside it. The process is in RUNNING
/// when this returns, so a Cancel right after the start finds it.
fn start_pipeline(app: AppHandle, args: Vec<String>, is_run: bool, job: Option<String>) {
    let (program, base_args) = pipeline_invocation();
    let edit_render = match args.as_slice() {
        [edit, render, job_id, clip] if edit == "edit" && render == "render-clip" => {
            json!({"job_id": job_id, "clip": clip})
        }
        _ => Value::Null,
    };
    let mut command = quiet_command(&program);
    command.args(base_args).arg("--jsonl").args(args).stdout(Stdio::piped()).stderr(Stdio::null());
    #[cfg(unix)]
    std::os::unix::process::CommandExt::process_group(&mut command, 0);
    let child = match command.spawn() {
        Ok(c) => c,
        Err(err) => {
            let _ = app.emit(
                "pipeline-event",
                json!({"event": "result", "run": is_run, "edit_render": edit_render, "ok": false, "error": format!("could not start pipeline: {err}")}),
            );
            return;
        }
    };
    if let Ok(mut running) = RUNNING.lock() {
        running.push(Running { pid: child.id(), is_run, job, stopped: false });
    }
    std::thread::spawn(move || stream_pipeline(&app, child, is_run, edit_render));
}

fn stream_pipeline(app: &AppHandle, mut child: Child, is_run: bool, edit_render: Value) {
    let pid = child.id();
    let mut saw_result = false;
    if let Some(stdout) = child.stdout.take() {
        for line in BufReader::new(stdout).lines().map_while(Result::ok) {
            if let Ok(mut value) = serde_json::from_str::<Value>(&line) {
                if let Some(event) = value.as_object_mut() {
                    event.insert("run".into(), is_run.into());
                    event.insert("edit_render".into(), edit_render.clone());
                }
                match value["event"].as_str() {
                    Some("result") => saw_result = true,
                    Some("job") => {
                        if let Ok(mut running) = RUNNING.lock() {
                            if let Some(r) = running.iter_mut().find(|r| r.pid == pid) {
                                r.job = value["job_id"].as_str().map(String::from);
                            }
                        }
                    }
                    _ => {}
                }
                let _ = app.emit("pipeline-event", value);
            }
        }
    }
    let waited = child.wait();
    let mut stopped = false;
    if let Ok(mut running) = RUNNING.lock() {
        stopped = running.iter().any(|r| r.pid == pid && r.stopped);
        running.retain(|r| r.pid != pid);
    }
    if let Ok(status) = waited {
        // The CLI emits a structured `result` event before returning nonzero
        // for an expected stage failure. Emitting `exited` as well races the
        // frontend listener and replaces the useful stage error with the
        // generic "exited unexpectedly" banner. Reserve `exited` for a
        // sidecar that died before it could report a result (panic, signal,
        // launch/runtime failure).
        if (!stopped && should_emit_exited(status.success(), saw_result))
            || (!edit_render.is_null() && !saw_result)
        {
            let _ = app.emit("pipeline-event", json!({
                "event": "exited", "run": is_run, "edit_render": edit_render, "code": status.code()
            }));
        }
    }
}

fn should_emit_exited(success: bool, saw_result: bool) -> bool {
    !success && !saw_result
}

#[cfg(test)]
mod tests {
    use super::{read_text_lossy, should_emit_exited};

    #[test]
    fn ansi_checkpoint_from_an_older_windows_build_still_parses() {
        let dir = std::env::temp_dir().join(format!("publikclip-lossy-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("score.json");
        // cp1252 em-dash (0x97) inside a JSON string: not valid UTF-8
        std::fs::write(&path, b"{\"data\": {\"summary\": \"a \x97 b\"}}").unwrap();
        let text = read_text_lossy(&path).expect("read");
        let value: serde_json::Value = serde_json::from_str(&text).expect("still JSON");
        assert_eq!(value["data"]["summary"].as_str().unwrap(), "a \u{FFFD} b");
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn delete_takes_only_a_real_folder_directly_in_jobs() {
        let jobs = std::env::temp_dir().join(format!("publikclip-del-{}", std::process::id())).join("jobs");
        std::fs::create_dir_all(jobs.join("one")).unwrap();
        for bad in ["", ".", "..", "../jobs", "one/..", "two"] {
            assert!(super::job_dir(&jobs, bad).is_err(), "{bad:?}");
        }
        #[cfg(unix)]
        {
            std::os::unix::fs::symlink(jobs.join("one"), jobs.join("link")).unwrap();
            assert!(super::job_dir(&jobs, "link").is_err());
        }
        assert_eq!(super::job_dir(&jobs, "one").unwrap(), jobs.join("one"));
        std::fs::remove_dir_all(jobs.parent().unwrap()).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn cancel_ends_the_run_and_its_children() {
        use std::io::Read;
        // The child holds the output pipe, as ffmpeg does under Python: it ends only with both.
        let mut cmd = super::quiet_command("sh");
        cmd.args(["-c", "echo up; sleep 60; true"]).stdout(std::process::Stdio::piped());
        std::os::unix::process::CommandExt::process_group(&mut cmd, 0);
        let mut child = cmd.spawn().unwrap();
        let mut out = child.stdout.take().unwrap();
        out.read_exact(&mut [0u8; 2]).unwrap();
        let pid = child.id();
        super::RUNNING.lock().unwrap().push(super::Running { pid, is_run: true, job: None, stopped: false });
        let reader = std::thread::spawn(move || {
            out.read_to_end(&mut Vec::new()).unwrap();
            child.wait().unwrap();
            super::RUNNING.lock().unwrap().retain(|r| r.pid != pid);
        });
        let start = std::time::Instant::now();
        super::stop_pipelines(|r| r.pid == pid).unwrap();
        reader.join().unwrap();
        assert!(start.elapsed().as_secs() < 15, "a child lived on for {:?}", start.elapsed());
    }

    #[test]
    fn structured_failure_does_not_become_generic_exit() {
        assert!(!should_emit_exited(false, true));
    }

    #[test]
    fn sidecar_without_result_still_reports_exit() {
        assert!(should_emit_exited(false, false));
    }

    #[test]
    fn successful_sidecar_never_reports_exit() {
        assert!(!should_emit_exited(true, false));
    }

    #[test]
    fn marketplace_id_and_url_validators_reject_flags_and_non_https() {
        use super::{campaign_id_ok, https_post_url_ok, marketplace_filter_ok};
        assert!(campaign_id_ok("clipster-0a1b2c3d-1111"));
        assert!(campaign_id_ok("vyro_mrbeast_ep1"));
        assert!(!campaign_id_ok(""));
        assert!(!campaign_id_ok("--help"));
        assert!(!campaign_id_ok("clipster/../bad"));

        assert!(https_post_url_ok("https://www.instagram.com/reel/ABC123/"));
        assert!(!https_post_url_ok("http://www.instagram.com/reel/ABC123/"));
        assert!(!https_post_url_ok("https://bad url with spaces"));

        assert!(marketplace_filter_ok("all"));
        assert!(marketplace_filter_ok("contentrewards"));
        assert!(marketplace_filter_ok("clipster"));
        assert!(marketplace_filter_ok("vyro"));
        assert!(marketplace_filter_ok("beast_games"));
        assert!(!marketplace_filter_ok("unknown_mkt"));
    }

    #[test]
    fn autoclip_project_dir_fallback_resolves_env_and_sibling_ops_dirs() {
        use super::resolve_autoclip_project_dir;
        let root = std::env::temp_dir().join(format!("publikclip-acdir-{}", std::process::id()));
        let env_dir = root.join("custom-autoclip");
        let missing_dir = root.join("missing-autoclip");
        let ops_main_dir = root.join("publikclip-ops-main").join("autoclip");
        let fallback_dir = root.join("fallback");
        std::fs::create_dir_all(&env_dir).unwrap();
        std::fs::create_dir_all(&ops_main_dir).unwrap();
        std::fs::write(env_dir.join("pyproject.toml"), "[project]
name='autoclip'
").unwrap();
        std::fs::write(ops_main_dir.join("pyproject.toml"), "[project]
name='autoclip'
").unwrap();

        let chosen_env = resolve_autoclip_project_dir(
            Some(env_dir.to_str().unwrap()),
            &[missing_dir.clone(), ops_main_dir.clone()],
            fallback_dir.clone(),
        );
        assert_eq!(chosen_env, env_dir);

        let chosen_sibling = resolve_autoclip_project_dir(
            None,
            &[missing_dir.clone(), ops_main_dir.clone()],
            fallback_dir.clone(),
        );
        assert_eq!(chosen_sibling, ops_main_dir);

        let chosen_fallback = resolve_autoclip_project_dir(None, &[missing_dir], fallback_dir.clone());
        assert_eq!(chosen_fallback, fallback_dir);
        std::fs::remove_dir_all(&root).ok();
    }

    #[test]
    fn research_args_allowlist_stays_strict() {
        use super::research_args_allowed;
        let v = |items: &[&str]| -> Vec<String> { items.iter().map(|s| s.to_string()).collect() };
        assert!(research_args_allowed(&v(&["research", "list"])));
        assert!(research_args_allowed(&v(&["connections"])));
        assert!(research_args_allowed(&v(&["disconnect", "vyro"])));
        assert!(!research_args_allowed(&v(&["loop"])));
        assert!(!research_args_allowed(&v(&["post"])));
        assert!(!research_args_allowed(&v(&["research", "unknown"])));
    }

    #[test]
    fn quit_asks_only_while_a_job_runs_and_only_once() {
        use super::should_ask_before_quit;
        assert!(should_ask_before_quit(true, false));
        assert!(!should_ask_before_quit(true, true));
        assert!(!should_ask_before_quit(false, false));
    }

    #[test]
    fn job_time_comes_from_the_job_id() {
        use super::job_started_at;
        assert_eq!(job_started_at("20261211-151502-a1b2c3").as_deref(), Some("2026-12-11T15:15:02"));
        assert_eq!(job_started_at("not-a-job"), None);
    }
}

/// Everything the review UI needs for one job, read straight off the job
/// dir's checkpoint files (artifacts are the truth).
#[tauri::command]
fn job_results(job_id: String) -> Result<Value, String> {
    let dir = home_dir().join("jobs").join(&job_id);
    if !dir.exists() {
        return Err(format!("no job dir for {job_id}"));
    }
    let read_stage = |name: &str| -> Value {
        read_text_lossy(&dir.join(format!("{name}.json")))
            .and_then(|s| serde_json::from_str::<Value>(&s).ok())
            .and_then(|v| v.get("data").cloned())
            .unwrap_or(Value::Null)
    };
    Ok(json!({
        "job_id": job_id,
        "dir": dir.to_string_lossy(),
        "ingest": read_stage("ingest"),
        "research": read_stage("research"),
        "score": read_stage("score"),
        "camera": read_stage("camera"),
        "render": read_stage("render"),
        "events": read_stage("events"),
        "candidates": read_stage("candidates"),
    }))
}

#[tauri::command]
fn list_job_dirs() -> Result<Vec<Value>, String> {
    let jobs_dir = home_dir().join("jobs");
    let mut out = vec![];
    if let Ok(entries) = fs::read_dir(&jobs_dir) {
        for entry in entries.flatten() {
            let id = entry.file_name().to_string_lossy().to_string();
            let dir = entry.path();
            let has_render = dir.join("render.json").exists();
            let has_ingest = dir.join("ingest.json").exists();
            let ingest = read_text_lossy(&dir.join("ingest.json"))
                .and_then(|s| serde_json::from_str::<Value>(&s).ok())
                .unwrap_or(Value::Null);
            let title = ingest["data"]["title"].as_str().map(String::from);
            // job.json (0.2.12+): the source as given and the last status the pipeline wrote.
            let meta = read_text_lossy(&dir.join("job.json"))
                .and_then(|s| serde_json::from_str::<Value>(&s).ok())
                .unwrap_or(Value::Null);
            let source = meta["source"].as_str().or(ingest["data"]["media_path"].as_str()).map(String::from);
            let started_at = job_started_at(&id);
            out.push(json!({
                "id": id, "title": title,
                "ingested": has_ingest, "rendered": has_render,
                "source": source,
                "status": meta["status"],
                "error": meta["error"],
                "started_at": started_at,
            }));
        }
    }
    out.sort_by(|a, b| b["id"].as_str().cmp(&a["id"].as_str()));
    Ok(out)
}

/// "20261211-151502-a1b2c3" -> "2026-12-11T15:15:02" (local time, as the pipeline wrote it).
fn job_started_at(id: &str) -> Option<String> {
    let b = id.as_bytes();
    if !id.is_ascii() || b.len() < 15 || b[8] != b'-' || !id[..8].bytes().chain(id[9..15].bytes()).all(|c| c.is_ascii_digit()) {
        return None;
    }
    Some(format!("{}-{}-{}T{}:{}:{}", &id[0..4], &id[4..6], &id[6..8], &id[9..11], &id[11..13], &id[13..15]))
}

#[tauri::command]
fn save_gemini_key(key: String) -> Result<bool, String> {
    merge_secret("gemini_api_key", json!(key.trim()))?;
    Ok(true)
}

#[tauri::command]
fn get_setup_state() -> Result<Value, String> {
    let secrets = home_dir().join("secrets.json");
    let has_key = fs::read_to_string(&secrets)
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .map(|v| v["gemini_api_key"].as_str().map(|k| !k.is_empty()).unwrap_or(false))
        .unwrap_or(false);
    let onboarded = home_dir().join("onboarded").exists();
    Ok(json!({"has_gemini_key": has_key, "onboarded": onboarded}))
}

#[tauri::command]
fn mark_onboarded() -> Result<(), String> {
    let home = home_dir();
    fs::create_dir_all(&home).map_err(|e| e.to_string())?;
    fs::write(home.join("onboarded"), "1").map_err(|e| e.to_string())
}

#[tauri::command]
async fn check_ollama() -> Result<Value, String> {
    let out = quiet_command("curl")
        .args(["-s", "-m", "3", "http://localhost:11434/api/tags"])
        .output()
        .map_err(|e| e.to_string())?;
    if !out.status.success() {
        return Ok(json!({"running": false, "models": []}));
    }
    let parsed: Value = serde_json::from_slice(&out.stdout).unwrap_or(json!({}));
    let models: Vec<String> = parsed["models"]
        .as_array()
        .map(|arr| arr.iter().filter_map(|m| m["name"].as_str().map(String::from)).collect())
        .unwrap_or_default();
    Ok(json!({"running": true, "models": models}))
}

/// Run `publikclip <args...>` and parse the last JSON line — the contract
/// edit_tool/ig_tool/the audio_* commands all rely on (progress lines, if
/// any, may precede the final payload).
fn run_cli_json(args: Vec<String>) -> Result<Value, String> {
    let (program, base_args) = pipeline_invocation();
    let mut full = base_args;
    full.extend(args);
    let out = quiet_command(&program)
        .args(&full)
        .output()
        .map_err(|e| e.to_string())?;
    let stdout = String::from_utf8_lossy(&out.stdout);
    let line = stdout.lines().rev().find(|l| l.trim_start().starts_with('{'));
    match line.and_then(|l| serde_json::from_str::<Value>(l).ok()) {
        Some(v) => Ok(v),
        None => Err(format!(
            "publikclip produced no JSON: {}",
            String::from_utf8_lossy(&out.stderr).chars().take(400).collect::<String>()
        )),
    }
}

/// Sync pipeline call that returns one JSON blob (edit context, visual
/// suggestions). Long-running render-clip goes through run_edit_render
/// instead so progress streams.
#[tauri::command]
async fn edit_tool(app: AppHandle, args: Vec<String>) -> Result<Value, String> {
    let is_context = args.first().is_some_and(|a| a == "context");
    let mut full = vec!["edit".to_string()];
    full.extend(args);
    let out = run_cli_json(full)?;
    if is_context {
        // The editor plays the SOURCE video (often in Videos or Movies), which is outside
        // the asset scope ($HOME/.publikclip/**). The file picker allows the file it picked,
        // but only until the app quits: after a restart the editor got a 403 and showed a
        // black preview (blind test, Windows). Allow this job's own source file again.
        if let Some(media) = out["media_path"].as_str() {
            allow_media(&app, media);
        }
    }
    Ok(out)
}

/// Let the webview play one media file through the asset protocol. Only the exact file.
fn allow_media(app: &AppHandle, media: &str) {
    let path = std::path::Path::new(media);
    if path.is_file() {
        let _ = app.asset_protocol_scope().allow_file(path);
    }
}

/// Fetches the curated starter pack — can take a while (several downloads),
/// so it streams progress over the same pipeline-event channel as
/// run_job/run_edit_render rather than blocking behind a sync call.
#[tauri::command]
fn run_audio_bootstrap(app: AppHandle) -> Result<(), String> {
    start_pipeline(app, vec!["audio".to_string(), "bootstrap".to_string()], false, None);
    Ok(())
}

#[tauri::command]
fn run_edit_render(app: AppHandle, job_id: String, clip: u32) -> Result<(), String> {
    let args = vec!["edit".to_string(), "render-clip".to_string(), job_id.clone(), clip.to_string()];
    start_pipeline(app, args, false, Some(job_id));
    Ok(())
}

#[tauri::command]
fn save_clip_edits(job_id: String, edits: Value) -> Result<(), String> {
    let path = home_dir().join("jobs").join(&job_id).join("clip_edits.json");
    // Merge: the app sends one clip's state at a time; other clips' edits
    // must survive.
    let mut current: Value = fs::read_to_string(&path)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_else(|| json!({}));
    if let (Some(obj), Some(new)) = (current.as_object_mut(), edits.as_object()) {
        for (k, v) in new {
            obj.insert(k.clone(), v.clone());
        }
    }
    fs::write(&path, serde_json::to_string_pretty(&current).unwrap()).map_err(|e| e.to_string())
}

#[tauri::command]
fn save_pexels_key(key: String) -> Result<bool, String> {
    // Same merge + chmod 600 path as every other key (a Pexels-first user
    // used to get the umask default here).
    merge_secret("pexels_api_key", json!(key.trim()))?;
    Ok(true)
}

fn save_secret(secret_key: &str, value: String) -> Result<bool, String> {
    let home = home_dir();
    fs::create_dir_all(&home).map_err(|e| e.to_string())?;
    let path = home.join("secrets.json");
    let mut current: Value = fs::read_to_string(&path)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_else(|| json!({}));
    current[secret_key] = json!(value.trim());
    fs::write(&path, serde_json::to_string_pretty(&current).unwrap()).map_err(|e| e.to_string())?;
    Ok(true)
}

#[tauri::command]
fn save_freesound_key(key: String) -> Result<bool, String> {
    save_secret("freesound_key", key)
}

#[tauri::command]
fn save_jamendo_key(key: String) -> Result<bool, String> {
    save_secret("jamendo_client_id", key)
}

#[tauri::command]
fn audio_keys_status() -> Result<Value, String> {
    let secrets = home_dir().join("secrets.json");
    let data: Value = fs::read_to_string(&secrets)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_else(|| json!({}));
    let has = |k: &str| data[k].as_str().map(|v| !v.is_empty()).unwrap_or(false);
    Ok(json!({
        "has_freesound_key": has("freesound_key"),
        "has_jamendo_key": has("jamendo_client_id"),
    }))
}

/// Local music/sfx library — import/list/remove, all shelling to `publikclip
/// audio ...` like edit_tool shells to `publikclip edit ...`.
#[tauri::command]
async fn audio_import(paths: Vec<String>, kind: String) -> Result<Value, String> {
    let mut args = vec!["audio".to_string(), "import".to_string()];
    args.extend(paths);
    args.push("--kind".to_string());
    args.push(kind);
    run_cli_json(args)
}

#[tauri::command]
async fn audio_list(kind: Option<String>, query: Option<String>) -> Result<Value, String> {
    let mut args = vec!["audio".to_string(), "list".to_string(), "--json".to_string()];
    if let Some(k) = kind {
        args.push("--kind".to_string());
        args.push(k);
    }
    if let Some(q) = query {
        if !q.is_empty() {
            args.push("--query".to_string());
            args.push(q);
        }
    }
    run_cli_json(args)
}

#[tauri::command]
async fn audio_remove(id: String) -> Result<Value, String> {
    run_cli_json(vec!["audio".to_string(), "remove".to_string(), id])
}

#[tauri::command]
async fn audio_search(
    query: String,
    source: String,
    kind: String,
    max_duration: Option<f64>,
    allow_attribution: bool,
) -> Result<Value, String> {
    let mut args = vec![
        "audio".to_string(),
        "search".to_string(),
        query,
        "--source".to_string(),
        source,
        "--kind".to_string(),
        kind,
        "--json".to_string(),
    ];
    if let Some(d) = max_duration {
        args.push("--max-duration".to_string());
        args.push(d.to_string());
    }
    if allow_attribution {
        args.push("--allow-attribution".to_string());
    }
    run_cli_json(args)
}

#[tauri::command]
async fn audio_fetch(source: String, source_id: String) -> Result<Value, String> {
    run_cli_json(vec!["audio".to_string(), "fetch".to_string(), source, source_id])
}

#[tauri::command]
async fn audio_suggest(job_id: String, clip: u32) -> Result<Value, String> {
    run_cli_json(vec![
        "edit".to_string(),
        "audio-suggest".to_string(),
        job_id,
        clip.to_string(),
    ])
}

#[tauri::command]
fn ig_status() -> Result<Value, String> {
    let path = home_dir().join("instagram.json");
    let connected = fs::read_to_string(&path)
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok());
    match connected {
        Some(v) => Ok(json!({
            "connected": true,
            "username": v["username"],
            "obtained_at": v["token_obtained_at"],
        })),
        None => Ok(json!({"connected": false})),
    }
}

/// Opens the approval page and waits for the callback.
#[tauri::command]
async fn ig_connect(app_id: String, app_secret: String) -> Result<String, String> {
    use std::io::Write;

    tauri::async_runtime::spawn_blocking(move || {
        let (program, mut args) = pipeline_invocation();
        args.extend(["ig".into(), "connect".into(), "--app-id".into(), app_id]);
        let error = "Could not connect to Instagram. Check your Meta app details and try again.";
        let mut child = quiet_command(&program)
            .args(&args)
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|_| error.to_string())?;
        let wrote = child.stdin.take().is_some_and(|mut stdin| {
            stdin.write_all(app_secret.as_bytes()).is_ok()
        });
        if !wrote {
            let _ = child.kill();
        }
        let status = child.wait().map_err(|_| error.to_string())?;
        if wrote && status.success() {
            Ok("Connected to Instagram.".to_string())
        } else {
            Err(error.to_string())
        }
    })
    .await
    .map_err(|_| "Could not connect to Instagram.".to_string())?
}

/// One-shot `publikclip ig <args...>` call returning the CLI's JSON line
/// (sync / overview / link / unlink / reject — same contract as edit_tool).
#[tauri::command]
async fn ig_tool(args: Vec<String>) -> Result<Value, String> {
    let mut full = vec!["ig".to_string()];
    full.extend(args);
    run_cli_json(full)
}

/// Private business context command (`publikclip context ...`) off the async executor so
/// slow reads never block video picking, account sign-in, or Skip (BC2).
#[tauri::command]
async fn business_context_tool(args: Vec<String>) -> Result<Value, String> {
    let mut full = vec!["context".to_string()];
    full.extend(args);
    tauri::async_runtime::spawn_blocking(move || run_cli_json(full))
        .await
        .map_err(|e| format!("business context task failed: {e}"))?
}

#[tauri::command]
fn export_clip(path: String, title: Option<String>) -> Result<String, String> {
    let src = PathBuf::from(&path);
    if !src.exists() {
        return Err("clip file missing".into());
    }
    let downloads = dirs_home().join("Downloads");
    let stem = title.unwrap_or_else(|| "publikclip".into());
    let safe: String = stem
        .chars()
        .map(|c| if c.is_alphanumeric() || c == ' ' || c == '-' { c } else { '_' })
        .collect::<String>()
        .trim()
        .replace(' ', "-")
        .chars()
        .take(60)
        .collect();
    let mut dest = downloads.join(format!("{safe}.mp4"));
    let mut n = 1;
    while dest.exists() {
        dest = downloads.join(format!("{safe}-{n}.mp4"));
        n += 1;
    }
    fs::copy(&src, &dest).map_err(|e| e.to_string())?;
    Ok(dest.to_string_lossy().to_string())
}

// ---------------------------------------------------------------------------
// Research (autoclip). The panel reads suggestions through one-shot
// `autoclip research ...` calls; nothing here can post, submit, join or run the
// loop (see research_args_allowed).
// ---------------------------------------------------------------------------

/// The marketplaces `autoclip connect` knows in the bot browser (RESEARCH.md 9.1, SITE-1, SITE-8).
/// CLIPPING is excluded because its terms (section 4) forbid automated browsers.
const RESEARCH_MARKETPLACES: [&str; 4] = ["clipster", "vyro", "tryshoot", "contentrewards"];
/// The marketplaces `autoclip connect --payouts` knows in the bot browser (PO1 / PO2, SITE-1, SITE-8).
const PAYOUT_MARKETPLACES: [&str; 5] = [
    "clipster",
    "vyro",
    "tryshoot",
    "promotefun",
    "contentrewards",
];

fn canonical_marketplace(name: &str) -> Option<&'static str> {
    match name.trim().to_ascii_lowercase().as_str() {
        "clipster" => Some("clipster"),
        "vyro" => Some("vyro"),
        "clipping" | "clipping.net" | "clippingnet" | "clipping_net" | "clipping-net" => Some("clipping"),
        "tryshoot" | "shoot" | "tryshoot.com" | "try_shoot" | "try-shoot" => Some("tryshoot"),
        "promotefun" | "promote" | "promote.fun" | "promote_fun" | "promote-fun" => Some("promotefun"),
        "contentrewards" | "content_rewards" | "content-rewards" | "cr" => Some("contentrewards"),
        _ => None,
    }
}

/// Same state dir the autoclip CLI uses, so the app and a local loop share it.
fn autoclip_home() -> PathBuf {
    match std::env::var("AUTOCLIP_HOME") {
        Ok(custom) if !custom.trim().is_empty() => PathBuf::from(custom),
        _ => dirs_home().join(".autoclip"),
    }
}

fn resolve_autoclip_project_dir(
    env_override: Option<&str>,
    candidates: &[PathBuf],
    fallback: PathBuf,
) -> PathBuf {
    if let Some(custom) = env_override.map(str::trim).filter(|s| !s.is_empty()) {
        let p = PathBuf::from(custom);
        if p.join("pyproject.toml").exists() {
            return p;
        }
    }
    for cand in candidates {
        if cand.join("pyproject.toml").exists() {
            return cand.clone();
        }
    }
    fallback
}

/// The autoclip project dir: checks `PUBLIKCLIP_AUTOCLIP_DIR` first, then sibling
/// dev checkouts (`../../autoclip`, `../../../publikclip-ops/autoclip`,
/// `../../../publikclip-ops-main/autoclip`), or bundled `resources/autoclip` in release.
fn autoclip_project_dir() -> PathBuf {
    let env_override = std::env::var("PUBLIKCLIP_AUTOCLIP_DIR").ok();
    if cfg!(debug_assertions) {
        let manifest = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let default_dev = manifest.join("../../autoclip");
        let candidates = [
            default_dev.clone(),
            manifest.join("../../../publikclip-ops/autoclip"),
            manifest.join("../../../publikclip-ops-main/autoclip"),
        ];
        resolve_autoclip_project_dir(env_override.as_deref(), &candidates, default_dev)
    } else {
        let bundled = packaged_resources().join("autoclip");
        resolve_autoclip_project_dir(env_override.as_deref(), &[], bundled)
    }
}

/// None with a plain-words reason when autoclip cannot be run.
fn autoclip_available() -> Result<PathBuf, String> {
    let dir = autoclip_project_dir();
    if !dir.join("pyproject.toml").exists() {
        return Err("The autoclip add-on is not installed.".to_string());
    }
    if !cfg!(debug_assertions) && !dir.join("uv.lock").exists() {
        return Err("The autoclip add-on is missing its lock file.".to_string());
    }
    Ok(dir.canonicalize().unwrap_or(dir))
}

/// Run `autoclip <args>` and return the last stdout line that starts with `{`.
fn run_autoclip_json(args: &[String]) -> Result<Value, String> {
    let out = bot::autoclip_command(args)?.output().map_err(|e| e.to_string())?;
    let stdout = String::from_utf8_lossy(&out.stdout);
    let line = stdout.lines().rev().find(|l| l.trim_start().starts_with('{'));
    match line.and_then(|l| serde_json::from_str::<Value>(l).ok()) {
        Some(v) => Ok(v),
        None => Err(format!(
            "autoclip produced no JSON: {}",
            String::from_utf8_lossy(&out.stderr).chars().take(400).collect::<String>()
        )),
    }
}

/// The allow-list of RESEARCH.md 9.2, on `args[0..2]` only:
/// `research list|run|show|queue|dismiss|restore|mark-used`, `connections`,
/// `disconnect`. Everything else (post, submit, pause, resume, loop, join,
/// scout, clip, fetch, a bare `research`, ...) is refused, so the web view can
/// never trigger posting or joining. `connect` is not here: it has its own
/// command that never takes a password.
fn research_args_allowed(args: &[String]) -> bool {
    match args.first().map(String::as_str) {
        Some("research") => matches!(
            args.get(1).map(String::as_str),
            Some("list" | "run" | "show" | "queue" | "dismiss" | "restore" | "mark-used")
        ),
        Some("connections" | "disconnect") => true,
        _ => false,
    }
}

/// A suggestion id as autoclip prints it: letters and digits only, never a flag.
fn research_id_ok(id: &str) -> bool {
    !id.is_empty() && id.len() <= 64 && id.chars().all(|c| c.is_ascii_alphanumeric())
}

#[tauri::command]
fn research_status() -> Value {
    let home = autoclip_home().to_string_lossy().to_string();
    match autoclip_available() {
        Ok(_) => json!({"available": true, "home": home}),
        Err(reason) => json!({"available": false, "reason": reason, "home": home}),
    }
}

#[tauri::command]
async fn research_tool(args: Vec<String>) -> Result<Value, String> {
    if !research_args_allowed(&args) {
        return Err("that autoclip command is not available from the app".to_string());
    }
    let mut full = args;
    if !full.iter().any(|a| a == "--json") {
        full.push("--json".to_string());
    }
    run_autoclip_json(&full)
}

/// Opens the marketplace's sign-in window through `autoclip connect` and tells
/// the UI when it ends. The person signs in by hand in that window: this
/// command takes no password and passes none.
#[tauri::command]
fn connect_marketplace(
    app: AppHandle,
    marketplace: String,
    accounts: Option<bool>,
    payouts: Option<bool>,
) -> Result<(), String> {
    let accounts_page = accounts.unwrap_or(false);
    let payouts_page = payouts.unwrap_or(false);
    if accounts_page && payouts_page {
        return Err("choose either accounts or payouts".to_string());
    }
    let Some(canon) = canonical_marketplace(&marketplace) else {
        return Err("unknown marketplace".to_string());
    };
    let allowed = if payouts_page {
        PAYOUT_MARKETPLACES.contains(&canon)
    } else {
        RESEARCH_MARKETPLACES.contains(&canon)
    };
    if !allowed {
        return Err("unknown marketplace".to_string());
    }
    let marketplace = canon.to_string();
    autoclip_available()?;
    std::thread::spawn(move || {
        let mut args = vec!["connect".to_string(), marketplace.clone()];
        if payouts_page {
            args.push("--payouts".to_string());
        } else if accounts_page {
            args.push("--accounts".to_string());
        }
        args.push("--json".to_string());
        let (status, synced) = match run_autoclip_json(&args) {
            Ok(v) => (
                v.get("status")
                    .or_else(|| v.get("connection").and_then(|c| c.get("status")))
                    .and_then(Value::as_str)
                    .unwrap_or("error")
                    .to_string(),
                v.get("synced").and_then(Value::as_bool).unwrap_or(false),
            ),
            Err(_) => ("error".to_string(), false),
        };
        let _ = app.emit(
            "connection-event",
            json!({
                "marketplace": marketplace,
                "status": status,
                "accounts": accounts_page,
                "payouts": payouts_page,
                "synced": synced,
            }),
        );
    });
    Ok(())
}

/// Queue a suggestion. In app mode this starts the usual clip job on the
/// returned `source_url` (for a reference row that is its related source, never
/// the reference video) with the suggestion's moment hints.
#[tauri::command]
async fn research_queue(
    app: AppHandle,
    id: String,
    llm: Option<String>,
    captions: Option<String>,
) -> Result<Value, String> {
    if !research_id_ok(&id) {
        return Err("bad suggestion id".to_string());
    }
    let id_for_restore = id.clone();
    let args = vec!["research".to_string(), "queue".to_string(), id, "--json".to_string()];
    let result = run_autoclip_json(&args)?;
    if result.get("ok").and_then(Value::as_bool) == Some(true)
        && result.get("mode").and_then(Value::as_str) == Some("app")
    {
        let source = result
            .get("source_url")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .ok_or_else(|| "queued, but there is no source video to clip".to_string())?
            .to_string();
        let hints = result
            .get("hints_file")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(String::from);
        if let Err(err) = start_run_job(app, source, llm, captions, hints, None) {
            // The job never started: put the suggestion back so it is not
            // stuck as queued with nothing running.
            let back = vec!["research".to_string(), "restore".to_string(), id_for_restore, "--json".to_string()];
            let _ = run_autoclip_json(&back);
            return Err(err);
        }
    }
    Ok(result)
}


fn campaign_id_ok(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 96
        && !id.starts_with('-')
        && id.chars().all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
}

fn marketplace_filter_ok(source: &str) -> bool {
    matches!(
        source,
        "all" | "clipster" | "vyro" | "clipping" | "tryshoot" | "promotefun" | "contentrewards" | "beast_games" | "beastgames"
    )
}

fn https_post_url_ok(url: &str) -> bool {
    let trimmed = url.trim();
    trimmed.starts_with("https://")
        && trimmed.len() > 10
        && trimmed.len() <= 512
        && !trimmed.chars().any(char::is_whitespace)
}

fn platform_ok(platform: &str) -> bool {
    matches!(platform, "instagram" | "youtube" | "tiktok" | "x")
}

#[tauri::command]
async fn marketplace_campaigns(
    source: Option<String>,
    search: Option<String>,
) -> Result<Value, String> {
    let mut args = vec!["marketplace".to_string(), "campaigns".to_string()];
    if let Some(src) = source.map(|s| s.trim().to_lowercase()).filter(|s| !s.is_empty()) {
        if !marketplace_filter_ok(&src) {
            return Err("unknown marketplace filter".to_string());
        }
        args.push("--source".to_string());
        args.push(src);
    }
    if let Some(q) = search.map(|s| s.trim().to_string()).filter(|s| !s.is_empty()) {
        if q.len() > 120 || q.starts_with('-') {
            return Err("invalid search query".to_string());
        }
        args.push("--search".to_string());
        args.push(q);
    }
    args.push("--json".to_string());
    run_autoclip_json(&args)
}

#[tauri::command]
async fn marketplace_scout(source: Option<String>) -> Result<Value, String> {
    let mut args = vec!["marketplace".to_string(), "scout".to_string()];
    if let Some(src) = source.map(|s| s.trim().to_lowercase()).filter(|s| !s.is_empty() && s != "all") {
        if !RESEARCH_MARKETPLACES.contains(&src.as_str()) {
            return Err("unknown marketplace".to_string());
        }
        args.push("--source".to_string());
        args.push(src);
    }
    args.push("--json".to_string());
    run_autoclip_json(&args)
}

/// Every refusal here comes before the run is started, so it is a plain "no" (CHAT-9): the user can fix it and try again.
#[tauri::command]
async fn marketplace_clip_campaign(
    app: AppHandle,
    campaign_id: String,
    llm: Option<String>,
    captions: Option<String>,
) -> Result<Value, String> {
    Ok(clip_campaign(app, campaign_id, llm, captions)
        .unwrap_or_else(|why| json!({"ok": false, "error": why})))
}

fn clip_campaign(
    app: AppHandle,
    campaign_id: String,
    llm: Option<String>,
    captions: Option<String>,
) -> Result<Value, String> {
    let cid = campaign_id.trim();
    if !campaign_id_ok(cid) {
        return Err("invalid campaign id".to_string());
    }
    let args = vec![
        "marketplace".to_string(),
        "clip-source".to_string(),
        cid.to_string(),
        "--json".to_string(),
    ];
    let result = run_autoclip_json(&args)?;
    if result.get("ok").and_then(Value::as_bool) != Some(true) {
        let msg = result
            .get("message")
            .or_else(|| result.get("error"))
            .and_then(Value::as_str)
            .unwrap_or("could not resolve campaign footage");
        return Err(msg.to_string());
    }
    let source_url = result
        .get("source_url")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| "campaign has no footage source url".to_string())?
        .to_string();
    let rec_preset = result
        .get("recommended_preset")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(String::from);
    let chosen_captions = captions.filter(|s| !s.trim().is_empty()).or(rec_preset);
    start_run_job(app, source_url, llm, chosen_captions, None, None)?;
    Ok(result)
}

#[tauri::command]
async fn marketplace_submit_url(
    campaign_id: String,
    post_url: String,
    platform: Option<String>,
) -> Result<Value, String> {
    let cid = campaign_id.trim();
    if !campaign_id_ok(cid) {
        return Err("invalid campaign id".to_string());
    }
    let url = post_url.trim();
    if !https_post_url_ok(url) {
        return Err("post URL must start with https://".to_string());
    }
    let mut args = vec![
        "marketplace".to_string(),
        "submit-url".to_string(),
        cid.to_string(),
        url.to_string(),
    ];
    if let Some(plat) = platform.map(|p| p.trim().to_lowercase()).filter(|p| !p.is_empty()) {
        if !platform_ok(&plat) {
            return Err("unsupported platform".to_string());
        }
        args.push("--platform".to_string());
        args.push(plat);
    }
    args.push("--json".to_string());
    run_autoclip_json(&args)
}

#[tauri::command]
async fn marketplace_sync(source: Option<String>) -> Result<Value, String> {
    let mut args = vec!["marketplace".to_string(), "sync".to_string()];
    if let Some(src) = source.map(|s| s.trim().to_lowercase()).filter(|s| !s.is_empty() && s != "all") {
        if !PAYOUT_MARKETPLACES.contains(&src.as_str()) {
            return Err("unknown marketplace".to_string());
        }
        args.push("--source".to_string());
        args.push(src);
    }
    args.push("--json".to_string());
    run_autoclip_json(&args)
}

#[tauri::command]
async fn marketplace_earnings() -> Result<Value, String> {
    let args = vec!["marketplace".to_string(), "earnings".to_string(), "--json".to_string()];
    run_autoclip_json(&args)
}

fn main() {
    // Headless start-path check for bot auto-restart (BR1-BR6): runs the exact startup check and exits.
    if std::env::var("PUBLIK_BOT_RESTART_ONLY").as_deref() == Ok("1") {
        let poll_ms = std::env::var("PUBLIK_BOT_RESTART_POLL_MS")
            .ok()
            .and_then(|v| v.trim().parse::<u64>().ok())
            .filter(|&v| v > 0)
            .unwrap_or(2000);
        let max_wait = std::env::var("PUBLIK_BOT_RESTART_MAX_WAIT_MS")
            .ok()
            .and_then(|v| v.trim().parse::<u64>().ok())
            .map(Duration::from_millis);
        let res = bot::restart_stale_bot_once(Duration::from_millis(poll_ms), max_wait);
        println!("{res}");
        std::process::exit(if res["ok"] == true { 0 } else { 1 });
    }
    // Updater test hook (PUBLIK_UPDATE_SELF_TEST): no window, no gate; see updates.rs.
    let update_self_test = updates::self_test_mode();
    let mut builder = tauri::Builder::default();
    // One app window only (first in the list, as the plugin asks): a second start of publikclip
    // ends at once and the running app shows its window. Two copies could run one video twice
    // (found on Windows). Not in the updater self-test, which runs beside nothing.
    if update_self_test.is_none() {
        builder = builder.plugin(tauri_plugin_single_instance::init(|app, args, _cwd| {
            // "Report a Bug" in the Windows taskbar menu starts the app with this argument.
            if args.iter().any(|a| a == publik_report::ARGUMENT) {
                return publik_report::open(app);
            }
            show_open_window(app)
        }));
    }
    updates::plugins(builder)
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .manage(publik_gate::GateState::default())
        .invoke_handler(tauri::generate_handler![
            run_job,
            resume_job,
            cancel_run,
            delete_job,
            job_results,
            list_job_dirs,
            save_gemini_key,
            get_setup_state,
            mark_onboarded,
            check_ollama,
            ig_status,
            ig_connect,
            ig_tool,
            edit_tool,
            run_edit_render,
            save_clip_edits,
            save_pexels_key,
            export_clip,
            publik_gate::publik_gate_ready,
            publik_gate::publik_gate_press,
            publik_gate::publik_status,
            publik_gate::publik_refresh,
            publik_gate::publik_set_choice,
            publik_report::publik_report,
            publik_report::publik_report_info,
            publik_report::publik_report_keep,
            publik_report::publik_report_asked,
            update::check_update,
            save_freesound_key,
            save_jamendo_key,
            audio_keys_status,
            audio_import,
            audio_list,
            audio_remove,
            audio_search,
            audio_fetch,
            audio_suggest,
            run_audio_bootstrap,
            research_status,
            research_tool,
            business_context_tool,
            connect_marketplace,
            research_queue,
            marketplace_campaigns,
            marketplace_scout,
            marketplace_clip_campaign,
            marketplace_submit_url,
            marketplace_sync,
            marketplace_earnings,
            bot::desk_read,
            bot::bot_app,
            bot::connect_local,
            bot::connect_local_code,
            bot::bot_review_gesture,
            bot::appeal_open_file,
            bot::ai_engine,
            bot::ai_engine_set,
            chat_setup::chat_setup_turn,
            chat_setup::chat_setup_cancel,
            chat_setup::chat_setup_load,
            chat_setup::chat_setup_save,
            chat_setup::chat_setup_reset,
            chat_setup::ai_chat_turn,
            chat_setup::ai_chat_load,
            chat_setup::ai_chat_save,
            chat_setup::ai_chat_reset,
            quit_now
        ])
        // Windows: the main window's Help menu holds "Check for Updates…" (updates.rs).
        .on_page_load(updates::on_page_load)
        .setup(move |app| {
            // Allow custom PUBLIKCLIP_HOME and AUTOCLIP_HOME directories (for example on D:)
            // in Tauri's asset protocol so clip videos and thumbnails load in the webview.
            let _ = app.asset_protocol_scope().allow_directory(home_dir(), true);
            let _ = app.asset_protocol_scope().allow_directory(autoclip_home(), true);
            if let Some(mode) = update_self_test {
                updates::run_self_test(app.handle(), mode);
                return Ok(());
            }
            updates::install_menu(app.handle());
            // Before the sign-in: a person who cannot sign in can report that.
            if let Err(e) = publik_report::setup(app.handle()) {
                eprintln!("publikclip: no menu entry for Report a Bug: {e}");
            }
            #[cfg(target_os = "macos")]
            ask_when_macos_quits(app.handle());
            // macOS: a copy outside Applications asks "Move to Applications" first (move_app.rs);
            // after a move this process ends and the copy in Applications starts.
            let handle = app.handle().clone();
            move_app::prompt_at_start(app.handle(), move || {
                // Update checks start before the gate, so a gate bug can be fixed by an update.
                updates::start(&handle);
                // If this home's bot is still running older bundled code, restart it silently once (BR1-BR6).
                bot::restart_stale_on_start(&handle);
                // Sign in with publik comes first: tauri.conf.json opens no window.
                // The publik module's gate (src/publik.rs) runs on its own thread,
                // draws its screens in a small window, and when the person is
                // signed in it starts the usage counts and opens the main window.
                publik_gate::start(&handle);
            });
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building publikclip")
        .run(|app, event| match event {
            // An exit while a job runs: ask in the main window first. An exit with a code (the
            // updater's restart) is never stopped.
            tauri::RunEvent::ExitRequested { api, code: None, .. } if must_ask_before_quit() => {
                api.prevent_exit();
                ask_before_quit(app);
            }
            tauri::RunEvent::WindowEvent { label, event: tauri::WindowEvent::CloseRequested { api, .. }, .. }
                if label == "main" && must_ask_before_quit() =>
            {
                api.prevent_close();
                ask_before_quit(app);
            }
            // However the app ends, the work it started ends with it. (The Windows installer of an
            // update ends the app with no Exit event: updates.rs stops the work before it.)
            tauri::RunEvent::Exit => {
                let _ = stop_pipelines(|_| true);
                if QUIT_STOP_BOT.load(Ordering::SeqCst) {
                    bot::stop_local_bot_sync();
                }
            }
            _ => {}
        });
}

/// A second start (single-instance plugin): show the running app's window, the studio when it is
/// open, else the sign-in window, in front and not minimized.
fn show_open_window(app: &AppHandle) {
    let window = app.get_webview_window("main").or_else(|| app.webview_windows().into_values().next());
    if let Some(w) = window {
        let _ = w.unminimize();
        let _ = w.show();
        let _ = w.set_focus();
    }
    eprintln!("publikclip: a second start ended; the open window is shown");
}

/// Show the main window and let its page ask once about the running cut and/or local posting bot (App.tsx).
fn ask_before_quit(app: &AppHandle) {
    if let Some(main) = app.get_webview_window("main") {
        let _ = main.unminimize();
        let _ = main.show();
        let _ = main.set_focus();
        let _ = app.emit_to(
            tauri::EventTarget::labeled("main"),
            CONFIRM_QUIT_EVENT,
            json!({ "run": pipeline_running(), "bot": bot::local_bot_running() }),
        );
    } else {
        quit_now(app.clone(), None);
    }
}
