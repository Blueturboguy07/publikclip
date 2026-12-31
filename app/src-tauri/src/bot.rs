//! The bridge to the posting bot: `autoclip app <verb>`, one JSON object per call.
//!
//! The web view never names a program or a flag. Every command below builds its own argument
//! list from values checked against a fixed list or pattern, and passes it as a list (no shell).
//! Every answer has one shape: `{ok: true, ...}` or `{ok: false, code, error}`.
//!
//! How the bot runs: uv builds an environment from the bot's lock file once, and the bot is then
//! started with that environment's own Python. So the `uv run publikclip` the bot starts for a
//! clip uses the pipeline's environment, never the bot's.

use std::collections::BTreeMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tauri::{AppHandle, Emitter};

use crate::{autoclip_available, autoclip_home, home_dir, packaged_resources, packaged_uv, publik_gate, quiet_command};

const PLATFORMS: [&str; 3] = ["youtube", "instagram", "tiktok"];
pub(crate) const ENGINES: [&str; 4] = ["publik", "claude", "gemini", "ollama"];
const CLIP_ACTIONS: [&str; 7] = ["approve", "hold", "drop", "retry", "post_next", "undo_drop", "use_edit"];
const CAMPAIGN_ACTIONS: [&str; 2] = ["work", "skip"];
const APPEAL_MODES: [&str; 3] = ["auto", "ask", "off"];
const PROFIT_PROFILES: [&str; 4] = ["max", "steady", "bold", "wins"];
const MARKETPLACES: [&str; 5] = ["clipster", "vyro", "clipping", "tryshoot", "contentrewards"];
const OTHER_SOURCE_KINDS: [&str; 2] = ["git", "folder"];
const APPEAL_ABOUT_MAX_CHARS: usize = 240;
const CALL_LIMIT: Duration = Duration::from_secs(25);
const MAINT_LIMIT: Duration = Duration::from_secs(60);
const APPEAL_SEND_LIMIT: Duration = Duration::from_secs(90);
const POST_NOW_LIMIT: Duration = Duration::from_secs(180);
const REMOTE_LIMIT: Duration = Duration::from_secs(35);

/* ---------- checks ---------- */

/// An account, clip or campaign id as the bot prints it. Never empty, never a flag.
fn id_ok(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 200
        && !id.starts_with('-')
        && id.chars().any(|c| c != '.')
        && id.chars().all(|c| c.is_alphanumeric() || "._:-@".contains(c))
}

fn handle_ok(handle: &str) -> bool {
    let h = handle.strip_prefix('@').unwrap_or(handle);
    !h.is_empty() && h.chars().count() <= 64 && !h.starts_with('-') && h.chars().all(|c| c.is_alphanumeric() || "._-".contains(c))
}

/// A YouTube channel id: UC and 22 more letters, digits, `_` or `-`.
fn channel_id_ok(id: &str) -> bool {
    id.len() == 24 && id.starts_with("UC") && id.chars().all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
}

/// One optional plain-text line about the owner for appeal drafts. No control chars, never a flag.
fn about_ok(text: &str) -> bool {
    text.chars().count() <= APPEAL_ABOUT_MAX_CHARS
        && !text.starts_with('-')
        && !text.chars().any(|c| c.is_control())
}

/// Plain text for titles, captions, reasons, or appeal drafts. Newlines allowed only when `multiline`.
fn text_ok(text: &str, max_chars: usize, multiline: bool) -> bool {
    text.chars().count() <= max_chars
        && !text.chars().any(|c| c.is_control() && !(multiline && (c == '\n' || c == '\r')))
}

/// Local file path passed to `clip-queue --file`. Must be non-empty and contain no control characters.
fn path_ok(value: &str) -> bool {
    !value.is_empty() && value.chars().count() <= 4096 && !value.chars().any(|c| c.is_control())
}

/// Folder path for an other-computer status source. Never a flag, no control chars (AC10).
fn folder_path_ok(value: &str) -> bool {
    !value.is_empty()
        && value.chars().count() <= 500
        && !value.starts_with('-')
        && !value.chars().any(|c| c.is_control())
}

/// Git remote URL for an other-computer status source. Never a flag, no whitespace or control chars (AC10).
fn git_url_ok(value: &str) -> bool {
    !value.is_empty()
        && value.chars().count() <= 500
        && !value.starts_with('-')
        && !value.chars().any(|c| c.is_whitespace() || c.is_control())
}

/// Git branch name for an other-computer status source (AC10).
fn git_branch_ok(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 120
        && !value.starts_with('-')
        && !value.starts_with('/')
        && !value.ends_with('/')
        && !value.contains("..")
        && !value.contains("//")
        && value.chars().all(|c| c.is_ascii_alphanumeric() || "._/-".contains(c))
}

/// Display name of another computer (AC10).
fn computer_name_ok(value: &str) -> bool {
    !value.trim().is_empty()
        && value.chars().count() <= 60
        && !value.starts_with('-')
        && !value.chars().any(|c| c.is_control())
}

/// The checksum of a rendered file, as the bot writes it.
fn sha256_ok(value: &str) -> bool {
    value.len() == 64 && value.chars().all(|c| c.is_ascii_digit() || ('a'..='f').contains(&c))
}

/// Which version of an appeal text was shown. A plain count from 0.
fn revision_ok(value: &str) -> bool {
    !value.is_empty() && value.len() <= 9 && value.chars().all(|c| c.is_ascii_digit())
}

/// One-based checklist row number for a Clipster brief approval.
fn row_ok(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 6
        && value.bytes().all(|b| b.is_ascii_digit())
        && matches!(value.parse::<u32>(), Ok(n) if n >= 1)
}

/// Footage link or local file path for `source-check`, `source-add`, and `source-remove`.
/// Accepts http(s) URLs, `file://` URIs, or local absolute/home paths; rejects flags and control chars.
fn source_url_ok(value: &str) -> bool {
    if value.is_empty()
        || value.chars().count() > 2048
        || value.starts_with('-')
        || value.chars().any(|c| c.is_control())
    {
        return false;
    }
    if let Some(rest) = value.strip_prefix("https://").or_else(|| value.strip_prefix("http://")) {
        return !rest.is_empty() && !rest.starts_with('/') && !value.chars().any(|c| c.is_whitespace());
    }
    if let Some(rest) = value.strip_prefix("file://") {
        return !rest.is_empty();
    }
    let bytes = value.as_bytes();
    let win_drive = bytes.len() >= 3
        && bytes[0].is_ascii_alphabetic()
        && bytes[1] == b':'
        && (bytes[2] == b'\\' || bytes[2] == b'/');
    value.starts_with('/') || value.starts_with("~/") || value.starts_with("\\\\") || win_drive
}

fn hours_ok(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 15
        && !value.starts_with('-')
        && value.chars().all(|c| c.is_ascii_digit() || c == ':' || c == '-' || c == ' ')
}

fn number_ok(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 16
        && value.chars().all(|c| c.is_ascii_digit() || c == '.' || c == '-')
        && value.chars().any(|c| c.is_ascii_digit())
}

fn refuse(code: &str, error: &str) -> Value {
    json!({"ok": false, "code": code, "error": error})
}

fn bad(what: &str) -> Value {
    refuse("bad_input", &format!("That {what} is not valid."))
}

/* ---------- where the bot is ---------- */

/// The bot's own environment. A build from source keeps the one in its folder.
fn env_dir(project: &Path) -> PathBuf {
    if cfg!(debug_assertions) {
        project.join(".venv")
    } else {
        home_dir().join("env-autoclip")
    }
}

fn env_python(env: &Path) -> PathBuf {
    if cfg!(target_os = "windows") {
        env.join("Scripts").join("python.exe")
    } else {
        env.join("bin").join("python")
    }
}

fn uv_program() -> PathBuf {
    if cfg!(debug_assertions) {
        find_program("uv").unwrap_or_else(|| PathBuf::from("uv"))
    } else {
        packaged_uv()
    }
}

/// A program on PATH or in the usual install places: an app started from the Finder or the
/// Start menu does not get the shell's PATH.
pub(crate) fn find_program(name: &str) -> Option<PathBuf> {
    let file = if cfg!(target_os = "windows") { format!("{name}.exe") } else { name.to_string() };
    let mut places: Vec<PathBuf> = std::env::var_os("PATH").map(|p| std::env::split_paths(&p).collect()).unwrap_or_default();
    let home = crate::dirs_home();
    places.push(home.join(".local").join("bin"));
    places.push(home.join(".claude").join("local"));
    places.push(PathBuf::from("/opt/homebrew/bin"));
    places.push(PathBuf::from("/usr/local/bin"));
    places.into_iter().map(|d| d.join(&file)).find(|p| p.is_file())
}

/// The lock file the environment was last built from: a new app version builds it again.
fn lock_stamp(project: &Path) -> Option<String> {
    let text = std::fs::read(project.join("uv.lock")).ok()?;
    let sum = text.iter().fold(0xcbf29ce484222325u64, |h, b| (h ^ u64::from(*b)).wrapping_mul(0x100000001b3));
    Some(format!("{sum:016x}"))
}

fn env_ready(project: &Path) -> bool {
    let env = env_dir(project);
    env_python(&env).is_file()
        && (cfg!(debug_assertions)
            || std::fs::read_to_string(env.join("publikclip-lock")).ok() == lock_stamp(project))
}

static PREPARING: AtomicBool = AtomicBool::new(false);
static PREPARE_ERROR: Mutex<Option<String>> = Mutex::new(None);

/// Builds the bot's environment in the background (first start: it downloads what it needs).
fn prepare(project: PathBuf) {
    if PREPARING.swap(true, Ordering::SeqCst) {
        return;
    }
    std::thread::spawn(move || {
        let env = env_dir(&project);
        let out = quiet_command(&uv_program().to_string_lossy())
            .args(["--directory"])
            .arg(&project)
            .args(["sync", "--frozen", "--no-dev"])
            .env("UV_PROJECT_ENVIRONMENT", &env)
            .stdin(Stdio::null())
            .output();
        let error = match out {
            Ok(o) if o.status.success() => {
                if let Some(stamp) = lock_stamp(&project) {
                    let _ = std::fs::write(env.join("publikclip-lock"), stamp);
                }
                None
            }
            Ok(o) => Some(last_line(&String::from_utf8_lossy(&o.stderr))),
            Err(e) => Some(e.to_string()),
        };
        if let Ok(mut slot) = PREPARE_ERROR.lock() {
            *slot = error;
        }
        PREPARING.store(false, Ordering::SeqCst);
    });
}

fn last_line(text: &str) -> String {
    text.lines().rev().map(str::trim).find(|l| !l.is_empty()).unwrap_or("").chars().take(200).collect()
}

/// What the bot and everything it starts must see.
fn bot_env(cmd: &mut Command) {
    cmd.env("AUTOCLIP_HOME", autoclip_home());
    if cfg!(debug_assertions) {
        return;
    }
    // The pipeline next to the bot, its own environment, and no write into the app bundle.
    cmd.env("PUBLIKCLIP_REPO", packaged_resources())
        .env("UV_PROJECT_ENVIRONMENT", home_dir().join("env"))
        .env("UV_FROZEN", "1")
        // The app updates itself: the bot never pulls or rewrites code.
        .env("AUTOCLIP_NO_SYNC", "1");
    if let Some(uv_dir) = packaged_uv().parent() {
        let folder = |name: &str| find_program(name).and_then(|p| p.parent().map(Path::to_path_buf));
        let places = bot_path(
            home_dir().join("bin"),
            uv_dir.to_path_buf(),
            std::env::var_os("PATH").map(|p| std::env::split_paths(&p).collect()).unwrap_or_default(),
            ["claude", "ffmpeg", "ffprobe"].into_iter().filter_map(folder),
        );
        if let Ok(joined) = std::env::join_paths(places) {
            cmd.env("PATH", joined);
        }
    }
}

/// The bot's PATH. The app's own ffmpeg and ffprobe come first. A computer with its own ffmpeg
/// never gets those, and an app started from the Finder does not see where that one is, so the
/// folders found on the computer come last.
fn bot_path(own_bin: PathBuf, uv_dir: PathBuf, path: Vec<PathBuf>, found: impl Iterator<Item = PathBuf>) -> Vec<PathBuf> {
    let mut places = vec![own_bin, uv_dir];
    places.extend(path);
    places.extend(found);
    places
}

/// `python -m <module> <args>` in the bot's environment, or the answer that says why not.
fn python_command(module: &str, args: &[String]) -> Result<Command, Value> {
    let project = autoclip_available().map_err(|e| refuse("bot_missing", &e))?;
    if !env_ready(&project) {
        let failed = PREPARE_ERROR.lock().ok().and_then(|mut s| s.take());
        if let Some(why) = failed {
            return Err(refuse("bot_setup_failed", &format!("The bot could not be set up: {why}")));
        }
        prepare(project);
        return Err(refuse("bot_preparing", "Setting up the bot. This takes a few minutes the first time."));
    }
    let mut cmd = quiet_command(&env_python(&env_dir(&project)).to_string_lossy());
    cmd.arg("-m").arg(module).args(args).current_dir(&project);
    let src = project.join("src");
    if src.is_dir() {
        let mut paths = vec![src];
        if let Some(existing) = std::env::var_os("PYTHONPATH") {
            paths.extend(std::env::split_paths(&existing));
        }
        if let Ok(joined) = std::env::join_paths(paths) {
            cmd.env("PYTHONPATH", joined);
        }
    }
    bot_env(&mut cmd);
    cmd.env_remove("AUTOCLIP_REVIEW_GESTURE");
    Ok(cmd)
}

/// The file that runs the same bot from a terminal, for the person's own agent.
fn launcher_text(cmd: &Command, windows: bool) -> String {
    let quote = |t: &std::ffi::OsStr| {
        let t = t.to_string_lossy();
        if windows { t.replace('%', "%%") } else { format!("'{}'", t.replace('\'', "'\\''")) }
    };
    let mut lines = if windows {
        vec!["@echo off".to_string(), "chcp 65001 >nul".into(), "setlocal".into()]
    } else {
        vec!["#!/bin/sh".to_string()]
    };
    for (name, value) in cmd.get_envs() {
        if let Some(value) = value {
            let (name, value) = (name.to_string_lossy(), quote(value));
            lines.push(if windows { format!("set \"{name}={value}\"") } else { format!("export {name}={value}") });
        }
    }
    if let Some(dir) = cmd.get_current_dir() {
        let dir = quote(dir.as_os_str());
        lines.push(if windows { format!("cd /d \"{dir}\"") } else { format!("cd {dir} || exit 1") });
    }
    let program = quote(cmd.get_program());
    lines.push(if windows {
        format!("\"{program}\" -m autoclip %*")
    } else {
        format!("exec {program} -m autoclip \"$@\"")
    });
    lines.join(if windows { "\r\n" } else { "\n" }) + if windows { "\r\n" } else { "\n" }
}

/// Writes that file and says where it is.
fn write_launcher() -> Result<PathBuf, String> {
    let cmd = autoclip_command(&[])?;
    let bin = home_dir().join("bin");
    std::fs::create_dir_all(&bin).map_err(|e| e.to_string())?;
    let file = bin.join(if cfg!(windows) { "autoclip.cmd" } else { "autoclip" });
    std::fs::write(&file, launcher_text(&cmd, cfg!(windows))).map_err(|e| e.to_string())?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o755)).map_err(|e| e.to_string())?;
    }
    Ok(file)
}

/// A command for the older one-shot verbs (research, marketplace).
pub(crate) fn autoclip_command(args: &[String]) -> Result<Command, String> {
    python_command("autoclip", args).map_err(|v| v["error"].as_str().unwrap_or("The bot is not available.").to_string())
}

/// Runs the command and returns the last line of its output that is a JSON object. A process
/// the bot leaves behind (the loop) may hold the pipe open: only the bot's own exit is waited for.
fn run_json(cmd: Command, limit: Duration) -> Value {
    run_json_with_input(cmd, limit, None)
}

fn run_json_with_input(mut cmd: Command, limit: Duration, input: Option<Vec<u8>>) -> Value {
    #[cfg(unix)]
    std::os::unix::process::CommandExt::process_group(&mut cmd, 0);
    // These leave a program running on purpose. It leads its own group on a Mac, but Windows still sees it as a child.
    let leaves_one = cmd.get_args().any(|a| a == "bot-start" || a == "account-signin-start" || a == "views-refresh" || a == "connect-run-start");
    let stdin = if input.is_some() { Stdio::piped() } else { Stdio::null() };
    let mut child = match cmd.stdin(stdin).stdout(Stdio::piped()).stderr(Stdio::piped()).spawn() {
        Ok(c) => c,
        Err(e) => return refuse("bot_broken", &format!("The bot could not start: {e}")),
    };
    if let (Some(mut pipe), Some(bytes)) = (child.stdin.take(), input) {
        std::thread::spawn(move || {
            let _ = pipe.write_all(&bytes);
        });
    }
    let found: Arc<Mutex<Option<Value>>> = Arc::default();
    let (done_tx, done_rx) = mpsc::channel::<()>();
    if let Some(out) = child.stdout.take() {
        let found = found.clone();
        std::thread::spawn(move || {
            for line in BufReader::new(out).lines().map_while(Result::ok) {
                if let Some(v) = json_line(&line) {
                    if let Ok(mut slot) = found.lock() {
                        *slot = Some(v);
                    }
                }
            }
            let _ = done_tx.send(());
        });
    }
    // Drained so that a long log never fills the pipe and stops the bot.
    if let Some(mut err) = child.stderr.take() {
        std::thread::spawn(move || {
            let mut sink = [0u8; 4096];
            while matches!(err.read(&mut sink), Ok(n) if n > 0) {}
        });
    }
    let start = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) if start.elapsed() < limit => std::thread::sleep(Duration::from_millis(30)),
            _ => {
                stop_tree(&mut child, leaves_one);
                return refuse("bot_timeout", "The bot did not answer in time.");
            }
        }
    }
    let _ = done_rx.recv_timeout(Duration::from_secs(2));
    let answer = found.lock().ok().and_then(|mut s| s.take());
    answer.unwrap_or_else(|| refuse("bot_broken", "The bot gave no answer."))
}

/// Stops a call that took too long together with the browser it opened, which would keep the account's profile busy.
fn stop_tree(child: &mut std::process::Child, leaves_one: bool) {
    let pid = child.id().to_string();
    if leaves_one {
        // the bot it started goes on; only the hanging call itself ends below
    } else if cfg!(windows) {
        let _ = quiet_command("taskkill").args(["/PID", &pid, "/T", "/F"]).output();
    } else {
        let _ = quiet_command("/bin/kill").args(["-KILL", "--", &format!("-{pid}")]).output();
    }
    let _ = child.kill();
    let _ = child.wait();
}

fn json_line(line: &str) -> Option<Value> {
    let line = line.trim();
    if !line.starts_with('{') {
        return None;
    }
    serde_json::from_str::<Value>(line).ok().filter(Value::is_object)
}

/// Fast check for whether the local posting bot loop (`bot.pid` in AUTOCLIP_HOME) is alive.
/// Returns false immediately without spawning anything when no `bot.pid` record exists.
pub(crate) fn local_bot_running() -> bool {
    let pid_file = autoclip_home().join("bot.pid");
    let Ok(text) = std::fs::read_to_string(&pid_file) else {
        return false;
    };
    let Ok(val) = serde_json::from_str::<Value>(&text) else {
        return false;
    };
    let Some(pid) = val.get("pid").and_then(Value::as_u64).filter(|&p| p > 0) else {
        return false;
    };
    if cfg!(windows) {
        quiet_command("tasklist")
            .args(["/FI", &format!("PID eq {pid}"), "/FO", "CSV", "/NH"])
            .output()
            .ok()
            .filter(|o| o.status.success())
            .map(|o| {
                let out = String::from_utf8_lossy(&o.stdout).to_lowercase();
                out.contains(&format!("\"{pid}\"")) && out.contains("python")
            })
            .unwrap_or(false)
    } else {
        quiet_command("/bin/ps")
            .args(["-p", &pid.to_string(), "-o", "command="])
            .output()
            .ok()
            .filter(|o| o.status.success())
            .map(|o| {
                let out = String::from_utf8_lossy(&o.stdout);
                out.contains("autoclip") && out.contains("loop")
            })
            .unwrap_or(false)
    }
}

/// Stops the local posting bot cleanly via `autoclip app bot-stop` when requested on app quit.
pub(crate) fn stop_local_bot_sync() {
    if !local_bot_running() {
        return;
    }
    let full = vec!["app".to_string(), "bot-stop".to_string()];
    if let Ok(cmd) = python_command("autoclip", &full) {
        let _ = run_json(cmd, CALL_LIMIT);
    }
}

static STARTUP_RESTART_STARTED: AtomicBool = AtomicBool::new(false);
static RESTART_ERROR: Mutex<Option<String>> = Mutex::new(None);

fn status_error_text(answer: &Value) -> String {
    answer["error"]
        .as_str()
        .or_else(|| answer["message"].as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("Unknown bot error.")
        .to_string()
}

pub(crate) fn restart_error() -> Option<String> {
    RESTART_ERROR.lock().ok().and_then(|s| s.clone())
}

pub(crate) fn set_restart_error(msg: Option<String>) {
    if let Ok(mut slot) = RESTART_ERROR.lock() {
        *slot = msg;
    }
}

pub(crate) fn apply_restart_state(verb: Option<&str>, answer: &mut Value) {
    if answer["ok"] != true {
        return;
    }
    if verb == Some("status") {
        if let Some(msg) = restart_error() {
            if let Some(bot_obj) = answer.get_mut("bot").and_then(Value::as_object_mut) {
                bot_obj.insert("restart_error".to_string(), json!(msg));
            }
        }
    } else if matches!(verb, Some("bot-start") | Some("bot-stop")) {
        set_restart_error(None);
    }
}

fn run_autoclip_app_sync(args: &[&str], extra_env: &[(&str, &str)]) -> Value {
    let mut full = vec!["app".to_string()];
    full.extend(args.iter().map(|s| (*s).to_string()));
    match python_command("autoclip", &full) {
        Ok(mut cmd) => {
            for (k, v) in extra_env {
                cmd.env(k, v);
            }
            run_json(cmd, CALL_LIMIT)
        }
        Err(answer) => answer,
    }
}

/// Synchronously check whether this home's running bot uses older code and restart it once (BR1-BR6).
pub(crate) fn restart_stale_bot_sync(poll_interval: Duration, max_wait: Option<Duration>) -> Value {
    if !autoclip_home().exists() {
        set_restart_error(None);
        return json!({"ok": true, "action": "not_running", "waited_for_post": false});
    }
    let project = match autoclip_available() {
        Ok(p) => p,
        Err(e) => {
            if local_bot_running() {
                let plain = format!("Could not restart the bot on the new version: {e}");
                set_restart_error(Some(plain.clone()));
                return json!({"ok": false, "action": "failed", "code": "bot_missing", "error": plain, "waited_for_post": false});
            }
            return json!({"ok": true, "action": "not_running", "waited_for_post": false});
        }
    };
    if !env_ready(&project) {
        prepare(project.clone());
        while PREPARING.load(Ordering::SeqCst) {
            std::thread::sleep(Duration::from_millis(250));
        }
        if !env_ready(&project) {
            let why = PREPARE_ERROR
                .lock()
                .ok()
                .and_then(|s| s.clone())
                .unwrap_or_else(|| "The bot environment could not be prepared.".to_string());
            if local_bot_running() {
                let plain = format!("Could not restart the bot on the new version: {why}");
                set_restart_error(Some(plain.clone()));
                return json!({"ok": false, "action": "failed", "code": "bot_setup_failed", "error": plain, "waited_for_post": false});
            }
            return json!({"ok": true, "action": "not_running", "waited_for_post": false});
        }
    }

    let started = Instant::now();
    let mut waited_for_post = false;
    let mut consecutive_db_locks: u32 = 0;

    loop {
        let res = run_autoclip_app_sync(&["bot-start"], &[("AUTOCLIP_RESTART", "1")]);
        match res["action"].as_str() {
            Some("not_running") if res["ok"] == true => {
                set_restart_error(None);
                return json!({"ok": true, "action": "not_running", "waited_for_post": waited_for_post});
            }
            Some("up_to_date") if res["ok"] == true => {
                set_restart_error(None);
                return json!({
                    "ok": true,
                    "action": "up_to_date",
                    "pid": res["pid"],
                    "code_version": res["code_version"],
                    "running_code_version": res["running_code_version"],
                    "waited_for_post": waited_for_post
                });
            }
            Some("restarted") if res["ok"] == true => {
                set_restart_error(None);
                return json!({
                    "ok": true,
                    "action": "restarted",
                    "pid": res["pid"],
                    "code_version": res["code_version"],
                    "running_code_version": res["running_code_version"],
                    "previous_code_version": res["previous_code_version"],
                    "waited_for_post": waited_for_post
                });
            }
            Some("wait_posting") if res["ok"] == true => {
                if res["db_locked"] == true {
                    consecutive_db_locks += 1;
                    if consecutive_db_locks > 30 {
                        let plain = "Could not restart the bot on the new version: Bot database is busy. Try again in a moment.".to_string();
                        set_restart_error(Some(plain.clone()));
                        return json!({"ok": false, "action": "failed", "code": "db_locked", "error": plain, "waited_for_post": waited_for_post});
                    }
                } else {
                    consecutive_db_locks = 0;
                }
                if max_wait.is_some_and(|limit| started.elapsed() >= limit) {
                    return json!({
                        "ok": true,
                        "action": "wait_posting",
                        "pid": res["pid"],
                        "code_version": res["code_version"],
                        "running_code_version": res["running_code_version"],
                        "posting": res["posting"],
                        "waited_for_post": waited_for_post
                    });
                }
                waited_for_post = true;
                std::thread::sleep(poll_interval);
            }
            Some("failed") => {
                let code = res["code"].as_str().unwrap_or("restart_failed");
                if code == "process_list_failed" && !local_bot_running() {
                    return json!({"ok": true, "action": "not_running", "waited_for_post": waited_for_post});
                }
                let plain = status_error_text(&res);
                set_restart_error(Some(plain.clone()));
                return json!({
                    "ok": false,
                    "action": "failed",
                    "code": code,
                    "error": plain,
                    "waited_for_post": waited_for_post
                });
            }
            _ => {
                if local_bot_running() {
                    let detail = status_error_text(&res);
                    let plain = format!("Could not restart the bot on the new version: {detail}");
                    set_restart_error(Some(plain.clone()));
                    return json!({
                        "ok": false,
                        "action": "failed",
                        "code": res["code"].as_str().unwrap_or("restart_failed"),
                        "error": plain,
                        "waited_for_post": waited_for_post
                    });
                }
                return json!({"ok": true, "action": "not_running", "waited_for_post": waited_for_post});
            }
        }
    }
}

/// At-most-once wrapper per app process for `restart_stale_bot_sync` (BR2).
pub(crate) fn restart_stale_bot_once(poll_interval: Duration, max_wait: Option<Duration>) -> Value {
    if STARTUP_RESTART_STARTED.swap(true, Ordering::SeqCst) {
        return json!({"ok": true, "action": "already_ran"});
    }
    restart_stale_bot_sync(poll_interval, max_wait)
}

/// Launch the once-per-app-start stale-bot restart check on a background thread (BR2).
pub(crate) fn restart_stale_on_start(app: &AppHandle) {
    if STARTUP_RESTART_STARTED.swap(true, Ordering::SeqCst) {
        return;
    }
    let handle = app.clone();
    std::thread::spawn(move || {
        let res = restart_stale_bot_sync(Duration::from_secs(2), None);
        let action = res["action"].as_str().unwrap_or("");
        if action == "restarted" || action == "failed" {
            let _ = handle.emit("bot-restart-updated", &res);
        }
    });
}

/// `autoclip app <args>`, off the window's thread.
/// An AI choice made while the bot was still being set up goes to it first (UX72).
async fn app_verb(args: Vec<String>) -> Value {
    let verb = args.first().cloned();
    if let Some(engine) = engine_waiting() {
        if verb.as_deref() != Some("set-llm") {
            let told = run_verb(words(&["set-llm", "--engine", &engine])).await;
            if told["ok"] == true {
                // Only this choice is done; a newer one made meanwhile still waits.
                if engine_waiting().as_deref() == Some(engine.as_str()) {
                    let _ = save_engine(&engine, false);
                }
            } else if verb.as_deref() == Some("bot-start") {
                return told; // never start it on another AI than the person chose
            }
        }
    }
    let mut answer = run_verb(args).await;
    apply_restart_state(verb.as_deref(), &mut answer);
    answer
}

async fn run_verb(args: Vec<String>) -> Value {
    let verb = args.first().map(String::as_str);
    let limit = match verb {
        Some("post-now") => POST_NOW_LIMIT,
        Some("appeal-send") => APPEAL_SEND_LIMIT,
        Some("clean-run") | Some("wipe") | Some("account-refresh-handle") => MAINT_LIMIT,
        Some("other-computer-status") | Some("other-computer-set") | Some("source-check") | Some("source-add") => REMOTE_LIMIT,
        _ => CALL_LIMIT,
    };
    let is_wipe = verb == Some("wipe");
    let task = tauri::async_runtime::spawn_blocking(move || {
        let mut full = vec!["app".to_string()];
        full.extend(args);
        match python_command("autoclip", &full) {
            Ok(mut cmd) => {
                if is_wipe {
                    cmd.env("PUBLIKCLIP_HOME", home_dir());
                }
                run_json(cmd, limit)
            }
            Err(answer) => answer,
        }
    });
    task.await.unwrap_or_else(|_| refuse("bot_broken", "The bot gave no answer."))
}

fn words(items: &[&str]) -> Vec<String> {
    items.iter().map(|s| s.to_string()).collect()
}

/* ---------- commands ---------- */

fn is_switch(flag: &str) -> bool {
    matches!(flag, "--purge" | "--clear" | "--dry-run" | "--full-volume" | "--clean" | "--refresh")
}

/// The flags each verb takes: name, and whether it must be there. Switches take no value.
fn flags_of(verb: &str) -> Option<&'static [(&'static str, bool)]> {
    Some(match verb {
        "status"
        | "bot-start"
        | "bot-stop"
        | "bot-resume"
        | "browser-status"
        | "browser-install"
        | "next"
        | "connect-run-start"
        | "connect-run-status"
        | "connect-run-stop"
        | "appeals-list"
        | "profit-get"
        | "limits-get"
        | "review-list"
        | "marketplaces-get"
        | "adlabel-status"
        | "views-refresh-status"
        | "clean-preview"
        | "clean-run"
        | "other-computer-clear"
        | "setup-state" => &[],
        "views-refresh" => &[("--account", false)],
        "views-list" => &[
            ("--account", false),
            ("--offset", false),
            ("--limit", false),
            ("--sort", false),
        ],
        "bot-pause" => &[("--reason", false)],
        "account-add" => &[("--platform", true), ("--handle", true), ("--channel-id", false)],
        "account-connect"
        | "account-check"
        | "account-refresh-handle"
        | "other-computer-move-here"
        | "clip-job"
        | "appeal-show"
        | "appeal-skip"
        | "campaign-end"
        | "campaign-handed-in"
        | "campaign-joined"
        | "caption-get" => &[("--id", true)],
        "account-resume" => &[("--id", true), ("--full-volume", false)],
        "account-set" => &[("--id", true), ("--active", false), ("--posting", false)],
        "account-remove" => &[("--id", true), ("--purge", false)],
        "account-signin-start" => &[("--platform", true), ("--id", false), ("--clean", false), ("--replace", false)],
        "connect-signin-control" => &[("--session", true), ("--action", true)],
        "account-signin-status" | "account-signin-cancel" => &[("--session", true)],
        "account-signin-pick" => &[("--session", true), ("--channel-id", true), ("--handle", false)],
        "set-llm" => &[("--engine", true)],
        "clip-set" => &[("--id", true), ("--action", true), ("--account", false)],
        "clip-queue" => &[("--file", true), ("--account", true), ("--campaign", false), ("--title", false)],
        "campaign-add" => &[
            ("--source", true), ("--url", true), ("--title", true), ("--platforms", true),
            ("--rules", false), ("--cpm", false), ("--min-views", false),
            ("--cap-per-post", false), ("--budget-left", false), ("--end-date", false),
            ("--footage", false), ("--rule-document", false),
        ],
        "campaign-set" => &[("--id", true), ("--action", true)],
        "campaign-brief" => &[("--id", true)],
        "campaign-brief-approve" => &[("--id", true), ("--revision", true), ("--row", true)],
        "source-check" => &[("--url", true)],
        "source-add" | "source-remove" => &[("--campaign-id", true), ("--url", true)],
        "appeals-settings-set" => &[("--mode", false), ("--about", false)],
        "appeal-draft-set" => &[("--id", true), ("--text", true)],
        "appeal-send" => &[("--id", true), ("--draft-revision", false)],
        "profit-set" => &[("--profile", false), ("--enabled", false)],
        "caption-set" => &[("--id", true), ("--title", false), ("--caption", false), ("--clear", false)],
        "post-now" => &[("--clip", true), ("--account", true), ("--dry-run", false), ("--render-sha256", false)],
        "limits-set" => &[
            ("--posting-hours", false),
            ("--paid-per-day", false),
            ("--min-gap-minutes", false),
            ("--disk-cap-gb", false),
            ("--hold-new-clips", false),
        ],
        "review-skip" | "review-undo" => &[("--id", true)],
        "review-approve" | "review-manual-post" => &[("--id", true), ("--revision", true)],
        "review-manual-record" => &[("--id", true), ("--revision", true), ("--url", true)],
        "review-mode-set" => &[("--name", true), ("--mode", true)],
        "marketplaces-set" => &[("--name", true), ("--new-clips", true)],
        "connection-self-confirm" => &[("--name", true), ("--confirmed", true)],
        "adlabel-fix" => &[("--limit", false), ("--dry-run", false)],
        "wipe" => &[("--confirm", true)],
        "other-computer-status" => &[("--refresh", false)],
        "other-computer-set" => &[("--kind", true), ("--name", true), ("--url", false), ("--branch", false), ("--path", false)],
        "topics-set" => &[("--topics", true), ("--account-id", false)],
        _ => return None,
    })
}

fn pasted_market_host(source: &str) -> Option<&'static str> {
    match source {
        "clipping" => Some("clipping.net"),
        "promotefun" => Some("promote.fun"),
        "tryshoot" => Some("tryshoot.com"),
        _ => None,
    }
}

fn web_url_ok(value: &str) -> bool {
    (value.starts_with("https://") || value.starts_with("http://"))
        && source_url_ok(value)
        && !value.contains('\\')
        && tauri::Url::parse(value).is_ok_and(|url| {
            url.has_host() && url.username().is_empty() && url.password().is_none()
        })
}

fn pasted_campaign_url_ok(source: &str, value: &str) -> bool {
    let Some(host) = pasted_market_host(source) else { return false; };
    let Some((authority, path)) = value.strip_prefix("https://").and_then(|url| url.split_once('/'))
        else { return false; };
    web_url_ok(value)
        && (authority.eq_ignore_ascii_case(host) || authority.eq_ignore_ascii_case(&format!("www.{host}")))
        && !path.split(['?', '#']).next().unwrap_or("").trim_matches('/').is_empty()
}

fn campaign_money_ok(value: &str, zero_ok: bool) -> bool {
    value.len() <= 24
        && value.bytes().all(|b| b.is_ascii_digit() || b == b'.')
        && value.parse::<f64>().is_ok_and(|n| n.is_finite() && (n > 0.0 || zero_ok && n == 0.0))
}

fn campaign_date_ok(value: &str) -> bool {
    // Calendar validity and UTC conversion belong to the bot's ISO date parser.
    if !value.is_ascii() || !(10..=40).contains(&value.len()) {
        return false;
    }
    let (date, time) = value.split_at(10);
    let digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
    if &date[4..5] != "-" || &date[7..8] != "-"
        || !digits(&date[..4]) || !digits(&date[5..7]) || !digits(&date[8..])
    {
        return false;
    }
    if time.is_empty() {
        return true;
    }
    let Some(time) = time.strip_prefix('T') else { return false; };
    let clock = if let Some(clock) = time.strip_suffix('Z') {
        clock
    } else {
        let Some((clock, zone)) = time.split_once(['+', '-']) else { return false; };
        if zone.len() != 5 || &zone[2..3] != ":" || !digits(&zone[..2]) || !digits(&zone[3..]) {
            return false;
        }
        clock
    };
    let mut parts = clock.split(':');
    let pair = |s: &str| s.len() == 2 && digits(s);
    parts.next().is_some_and(pair)
        && parts.next().is_some_and(pair)
        && parts.next().map_or(true, |seconds| {
            seconds.split_once('.').map_or_else(|| pair(seconds), |(whole, fraction)| {
                pair(whole) && fraction.len() <= 6 && digits(fraction)
            })
        })
        && parts.next().is_none()
}

fn campaign_footage(value: &str) -> Option<Vec<String>> {
    if value.len() > 64_000 {
        return None;
    }
    let urls = serde_json::from_str::<Vec<String>>(value).ok()?;
    (!urls.is_empty() && urls.len() <= 12 && urls.iter().all(|url| web_url_ok(url))).then_some(urls)
}

fn campaign_text_ok(text: &str) -> bool {
    text.chars().count() <= 20_000
        && !text.chars().any(|c| c.is_control() && !matches!(c, '\r' | '\n' | '\t'))
}

fn campaign_documents(value: &str) -> Option<Vec<(String, String)>> {
    if value.len() > 1_200_000 {
        return None;
    }
    let docs = serde_json::from_str::<Vec<(String, String)>>(value).ok()?;
    (!docs.is_empty() && docs.len() <= 12 && docs.iter().all(|(url, text)| {
        web_url_ok(url) && !text.trim().is_empty() && campaign_text_ok(text)
    })).then_some(docs)
}

fn value_ok(verb: &str, flag: &str, value: &str) -> bool {
    match flag {
        "--source" => pasted_market_host(value).is_some(),
        "--platforms" => value.split(',').all(|platform| PLATFORMS.contains(&platform)),
        "--rules" => campaign_text_ok(value),
        "--cpm" | "--cap-per-post" => campaign_money_ok(value, false),
        "--budget-left" => campaign_money_ok(value, true),
        "--min-views" => !value.is_empty() && value.len() <= 16
            && value.bytes().all(|b| b.is_ascii_digit())
            && value.parse::<u64>().is_ok_and(|n| n <= 9_007_199_254_740_991),
        "--end-date" => campaign_date_ok(value),
        "--footage" => campaign_footage(value).is_some(),
        "--rule-document" => campaign_documents(value).is_some(),
        "--url" if verb == "campaign-add" => web_url_ok(value),
        "--title" if verb == "campaign-add" => !value.trim().is_empty() && text_ok(value, 200, false),
        "--platform" => PLATFORMS.contains(&value),
        "--handle" => handle_ok(value),
        "--channel-id" => channel_id_ok(value),
        "--id" | "--account" | "--session" | "--clip" | "--campaign" | "--campaign-id" | "--replace" => id_ok(value),
        "--file" => path_ok(value),
        "--render-sha256" => sha256_ok(value),
        "--draft-revision" => revision_ok(value),
        "--active" | "--posting" | "--enabled" | "--hold-new-clips" | "--new-clips" | "--confirmed" => value == "true" || value == "false",
        "--name" if verb == "other-computer-set" => computer_name_ok(value),
        "--kind" if verb == "other-computer-set" => OTHER_SOURCE_KINDS.contains(&value),
        "--url" if verb == "other-computer-set" => git_url_ok(value),
        "--branch" if verb == "other-computer-set" => git_branch_ok(value),
        "--path" if verb == "other-computer-set" => folder_path_ok(value),
        "--name" if verb == "connection-self-confirm" => value == "clipping",
        "--name" if matches!(verb, "marketplaces-set" | "review-mode-set") => MARKETPLACES.contains(&value),
        "--mode" if verb == "review-mode-set" => matches!(value, "ask_first" | "automatic"),
        "--revision" => sha256_ok(value),
        "--row" if verb == "campaign-brief-approve" => row_ok(value),
        "--url" if matches!(verb, "source-check" | "source-add" | "source-remove") => source_url_ok(value),
        "--url" => value.starts_with("https://") && text_ok(value, 2048, false),
        "--engine" => ENGINES.contains(&value),
        "--action" if verb == "connect-signin-control" => matches!(value, "open" | "stop"),
        "--action" if verb == "clip-set" => CLIP_ACTIONS.contains(&value),
        "--action" => CAMPAIGN_ACTIONS.contains(&value),
        "--mode" => APPEAL_MODES.contains(&value),
        "--about" => about_ok(value),
        "--profile" => PROFIT_PROFILES.contains(&value),
        "--title" if verb == "clip-queue" => text_ok(value, 160, false),
        "--title" => text_ok(value, 200, false),
        "--caption" => text_ok(value, 5000, true),
        "--text" => text_ok(value, 2000, true),
        "--reason" => text_ok(value, 240, false),
        "--posting-hours" => hours_ok(value),
        "--paid-per-day" | "--min-gap-minutes" | "--disk-cap-gb" | "--limit" | "--offset" => number_ok(value),
        "--sort" => matches!(value, "newest" | "views" | "earnings" | "account"),
        "--confirm" => text_ok(value, 32, false),
        _ => false,
    }
}

/// The values of an accepted call by flag, or what is wrong with it.
fn checked<'a>(verb: &str, args: &'a [String]) -> Result<BTreeMap<&'a str, &'a str>, &'static str> {
    let flags = flags_of(verb).ok_or("action")?;
    let mut found = BTreeMap::new();
    let mut rest = args.iter();
    while let Some(flag) = rest.next() {
        let flag = flag.as_str();
        if !flags.iter().any(|(name, _)| *name == flag) {
            return Err("option");
        }
        let value = if is_switch(flag) {
            ""
        } else {
            let value = rest.next().ok_or("value")?.as_str();
            if !value_ok(verb, flag, value) {
                return Err("value");
            }
            value
        };
        if found.insert(flag, value).is_some() {
            return Err("option");
        }
    }
    if flags.iter().any(|(name, needed)| *needed && !found.contains_key(name)) {
        return Err("request");
    }
    if verb == "campaign-add" && !pasted_campaign_url_ok(found["--source"], found["--url"]) {
        return Err("campaign link");
    }
    // An account is added with its platform; a channel is picked inside a sign-in that is YouTube already.
    if verb != "account-signin-pick"
        && found.contains_key("--channel-id")
        && found.get("--platform") != Some(&"youtube")
    {
        return Err("channel id");
    }
    if matches!(verb, "appeals-settings-set" | "profit-set" | "limits-set") && found.is_empty() {
        return Err("request");
    }
    if verb == "caption-set" {
        let has_clear = found.contains_key("--clear");
        let has_title = found.contains_key("--title");
        let has_caption = found.contains_key("--caption");
        if has_clear && (has_title || has_caption) {
            return Err("request");
        }
        if !has_clear && !(has_title && has_caption) {
            return Err("request");
        }
    }
    Ok(found)
}

/// Keep pasted text off the OS command line. Expand the desktop list values into ordinary bot argv.
fn add_campaign(found: BTreeMap<&str, &str>) -> Vec<String> {
    let mut args = Vec::new();
    for (flag, value) in found {
        match flag {
            "--footage" => {
                if let Some(urls) = campaign_footage(value) {
                    for url in urls {
                        args.extend([flag.to_string(), url]);
                    }
                }
            }
            "--rule-document" => {
                if let Some(docs) = campaign_documents(value) {
                    for (url, text) in docs {
                        // Leading whitespace keeps a pasted line starting with '-' from becoming an option.
                        args.extend([flag.to_string(), url, format!(" {text}")]);
                    }
                }
            }
            _ => args.push(format!("{flag}={value}")),
        }
    }
    args
}

/// Build safe argv pairs so values starting with `-` (such as negative numbers or leading dashes in captions)
/// are passed as `--flag=value` instead of looking like a CLI flag to Python argparse.
fn encode_args(args: &[String]) -> Vec<String> {
    let mut out = Vec::with_capacity(args.len());
    let mut iter = args.iter();
    while let Some(flag) = iter.next() {
        if is_switch(flag) {
            out.push(flag.clone());
        } else if let Some(val) = iter.next() {
            if val.starts_with('-') {
                out.push(format!("{flag}={val}"));
            } else {
                out.push(flag.clone());
                out.push(val.clone());
            }
        }
    }
    out
}

/* ---------- commands ---------- */

/// `autoclip app <verb> <args>` for the screens. Only the verbs and values above get through.
#[tauri::command]
pub(crate) async fn bot_app(verb: String, args: Vec<String>) -> Value {
    if review_gesture_only(&verb) {
        return refuse("desktop_required", "Use the button in PublikClip for this action.");
    }
    let engine = match checked(&verb, &args) {
        Ok(found) if verb == "campaign-add" => {
            let input = json!(add_campaign(found)).to_string().into_bytes();
            return tauri::async_runtime::spawn_blocking(move || {
                let args = words(&["app", "campaign-add", "--desktop-input"]);
                match python_command("autoclip", &args) {
                    Ok(mut cmd) => {
                        cmd.env("PYTHONUTF8", "1");
                        run_json_with_input(cmd, POST_NOW_LIMIT, Some(input))
                    }
                    Err(answer) => answer,
                }
            }).await.unwrap_or_else(|_| refuse("bot_broken", "The bot gave no answer."));
        }
        Ok(found) => found.get("--engine").map(|e| e.to_string()),
        Err(what) => return bad(what),
    };
    // Who does the AI work is the app's setting too, and holds with no bot on this computer.
    if let Some(engine) = engine {
        return match choose_engine(&engine).await {
            Ok(bot) => json!({"ok": true, "llm": engine, "bot": bot}),
            Err(answer) => answer,
        };
    }
    let for_agent = verb == "next";
    let mut full = vec![verb];
    full.extend(encode_args(&args));
    let mut answer = app_verb(full).await;
    if for_agent && answer["ok"] == true {
        match write_launcher() {
            Ok(file) => answer["cli"] = json!(file.to_string_lossy()),
            Err(why) => return refuse("no_command", &format!("The command for your agent could not be saved: {why}")),
        }
    }
    answer
}

// Kept outside bot_app and the chat/agent command allowlist.
const CONNECT_MARKETS: [&str; 5] = ["clipster", "vyro", "tryshoot", "promotefun", "contentrewards"];

fn canonical_connect_market(name: &str) -> Option<&'static str> {
    match name.trim().to_ascii_lowercase().as_str() {
        "clipster" => Some("clipster"),
        "vyro" => Some("vyro"),
        // CLIPPING terms (section 4) forbid automated browsers; never accept clipping in connect_local.
        "tryshoot" | "shoot" | "tryshoot.com" | "try_shoot" | "try-shoot" => Some("tryshoot"),
        "promotefun" | "promote" | "promote.fun" | "promote_fun" | "promote-fun" => Some("promotefun"),
        "contentrewards" | "content_rewards" | "content-rewards" | "cr" => Some("contentrewards"),
        _ => None,
    }
}
static CONNECT_INPUTS: Mutex<BTreeMap<String, ChildStdin>> = Mutex::new(BTreeMap::new());

#[derive(serde::Deserialize, serde::Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", rename_all_fields = "camelCase")]
pub(crate) enum ConnectRequest {
    SignIn {
        target: String,
        session: String,
        account_id: Option<String>,
        handle: Option<String>,
        login: Option<String>,
        password: Option<String>,
        manual: bool,
        /// Made in the last days: warm it up from the first day.
        #[serde(default)]
        new_account: bool,
    },
    FollowUp {
        target: String,
        session: String,
        account_id: String,
    },
    Approve {
        attempts: Vec<String>,
        markets: Vec<String>,
    },
}

fn connect_session_ok(session: &str) -> bool {
    session.len() == 36 && session.bytes().all(|b| b.is_ascii_hexdigit() || b == b'-')
}

fn send_connect_input(w: &mut ChildStdin, payload: &impl serde::Serialize) -> bool {
    serde_json::to_writer(&mut *w, payload).is_ok() && w.write_all(b"\n").is_ok() && w.flush().is_ok()
}

fn connect_start(mut request: ConnectRequest) -> Value {
    let session = match &mut request {
        ConnectRequest::SignIn { target, session, account_id, handle, login, password, manual, new_account } => {
            let social = PLATFORMS.contains(&target.as_str());
            if !social {
                let Some(canon) = canonical_connect_market(target) else {
                    return refuse("bad_input", "Check the sign-in fields and try again.");
                };
                *target = canon.to_string();
            }
            if !connect_session_ok(session)
                || account_id.as_deref().is_some_and(|id| !social || !id_ok(id))
                || handle.as_deref().is_some_and(|h| !handle_ok(h))
                || login.as_deref().is_some_and(|s| !text_ok(s, 254, false))
                || password.as_deref().is_some_and(|s| s.is_empty() || s.len() > 1024 || s.contains('\0'))
                || (!social && (!*manual || login.is_some() || password.is_some()))
                || (*manual && (login.is_some() || password.is_some()))
                || (!*manual && login.is_none())
                || (*new_account && !social)
            {
                return refuse("bad_input", "Check the sign-in fields and try again.");
            }
            Some(session.clone())
        }
        ConnectRequest::FollowUp { target, session, account_id } => {
            let Some(canon) = canonical_connect_market(target) else {
                return refuse("bad_input", "Choose a marketplace connection.");
            };
            *target = canon.to_string();
            if !connect_session_ok(session) || !id_ok(account_id) {
                return refuse("bad_input", "Choose a marketplace connection.");
            }
            Some(session.clone())
        }
        ConnectRequest::Approve { attempts, markets } => {
            if attempts.len() > 64 || attempts.iter().any(|s| !connect_session_ok(s))
                || markets.len() > CONNECT_MARKETS.len()
            {
                return refuse("bad_input", "Check the accounts selected for setup.");
            }
            let mut normalized = Vec::with_capacity(markets.len());
            for m in markets.iter() {
                let Some(canon) = canonical_connect_market(m) else {
                    return refuse("bad_input", "Check the accounts selected for setup.");
                };
                if !normalized.iter().any(|x| x == canon) {
                    normalized.push(canon.to_string());
                }
            }
            *markets = normalized;
            None
        }
    };
    let mut cmd = match python_command("autoclip.connect_setup", &[]) {
        Ok(cmd) => cmd,
        Err(answer) => return answer,
    };
    let failed = || refuse("connect_failed", "The account setup worker could not start.");
    let mut child = match cmd.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null()).spawn() {
        Ok(child) => child,
        Err(_) => return failed(),
    };
    let sent = child.stdin.take().and_then(|mut input| {
        send_connect_input(&mut input, &request).then_some(input)
    });
    drop(request);
    let (Some(output), Some(input)) = (child.stdout.take(), sent) else {
        let _ = child.kill();
        let _ = child.wait();
        return failed();
    };
    if let Some(ref sid) = session {
        let Ok(mut inputs) = CONNECT_INPUTS.lock() else {
            let _ = child.kill();
            let _ = child.wait();
            return failed();
        };
        if inputs.contains_key(sid) {
            let _ = child.kill();
            let _ = child.wait();
            return refuse("busy", "This sign-in is already running.");
        }
        inputs.insert(sid.clone(), input);
    } else {
        drop(input);
    }
    let (tx, rx) = mpsc::sync_channel(1);
    let sid_after = session.clone();
    std::thread::spawn(move || {
        let mut stdout = BufReader::new(output);
        let mut line = String::new();
        let _ = stdout.read_line(&mut line);
        let _ = tx.send(json_line(&line));
        let _ = child.wait();
        if let Some(sid) = sid_after {
            if let Ok(mut inputs) = CONNECT_INPUTS.lock() {
                inputs.remove(&sid);
            }
        }
    });
    match rx.recv_timeout(CALL_LIMIT) {
        Ok(Some(answer)) => answer,
        _ => {
            if let Some(sid) = session {
                if let Ok(mut inputs) = CONNECT_INPUTS.lock() {
                    inputs.remove(&sid);
                }
            }
            failed()
        }
    }
}

#[tauri::command]
pub(crate) async fn connect_local(request: ConnectRequest) -> Value {
    tauri::async_runtime::spawn_blocking(move || connect_start(request))
        .await
        .unwrap_or_else(|_| refuse("connect_failed", "Could not start account setup."))
}

#[tauri::command]
pub(crate) async fn connect_local_code(session: String, code: String) -> Value {
    if !connect_session_ok(&session) || !(4..=10).contains(&code.len()) || !code.bytes().all(|b| b.is_ascii_digit()) {
        return refuse("bad_code", "Enter the digits from the site’s code.");
    }
    tauri::async_runtime::spawn_blocking(move || {
        if let Ok(mut inputs) = CONNECT_INPUTS.lock() {
            if let Some(input) = inputs.get_mut(&session) {
                #[derive(serde::Serialize)]
                struct Code<'a> { code: &'a str }
                if send_connect_input(input, &Code { code: &code }) {
                    return json!({"ok": true});
                }
            }
        }
        refuse("finished", "This sign-in attempt ended. Try again.")
    }).await.unwrap_or_else(|_| refuse("connect_failed", "Could not send the code."))
}

fn review_gesture_only(verb: &str) -> bool {
    matches!(verb, "review-approve" | "review-mode-set" | "review-manual-post" | "review-manual-record")
}

/// The review screen uses this command after a trusted click or native form submit.
#[tauri::command]
pub(crate) async fn bot_review_gesture(window: tauri::WebviewWindow, verb: String, args: Vec<String>) -> Value {
    if window.label() != "main" || !review_gesture_only(&verb) {
        return refuse("desktop_required", "Use the button in PublikClip for this action.");
    }
    if let Err(what) = checked(&verb, &args) {
        return bad(what);
    }
    let limit = if verb == "review-manual-record" { Duration::from_secs(50) } else { CALL_LIMIT };
    let mut full = vec!["app".to_string(), verb];
    full.extend(encode_args(&args));
    tauri::async_runtime::spawn_blocking(move || match python_command("autoclip", &full) {
        Ok(mut command) => {
            command.env("AUTOCLIP_REVIEW_GESTURE", "publikclip-review-v1");
            run_json(command, limit)
        }
        Err(answer) => answer,
    }).await.unwrap_or_else(|_| refuse("bot_broken", "The bot gave no answer."))
}

fn check_appeal_open_path(root: &Path, path: &Path) -> Result<PathBuf, (&'static str, &'static str)> {
    if !path.is_absolute() {
        return Err(("bad_input", "Use an absolute evidence file path."));
    }
    let root = root
        .canonicalize()
        .map_err(|_| ("not_found", "No appeals folder exists on this computer yet."))?;
    let file = path
        .canonicalize()
        .map_err(|_| ("not_found", "That evidence file could not be found."))?;
    if !file.is_file() {
        return Err(("bad_input", "Select an evidence file."));
    }
    check_resolved_appeal_path(&root, &file)?;
    Ok(file)
}

fn check_resolved_appeal_path(root: &Path, file: &Path) -> Result<(), (&'static str, &'static str)> {
    if !file.is_absolute() || file == root || !file.starts_with(root) {
        return Err(("bad_input", "Only files inside the appeals evidence folder can be opened."));
    }
    let extension = file.extension().and_then(|ext| ext.to_str()).map(str::to_ascii_lowercase);
    if !matches!(
        extension.as_deref(),
        Some(
            "pdf" | "png" | "jpg" | "jpeg" | "webp" | "gif" | "bmp" | "heic" |
            "mp4" | "mov" | "webm" | "mkv" | "m4v"
        )
    ) {
        return Err(("bad_input", "Only pictures, videos and PDFs can be opened."));
    }
    Ok(())
}

/// Open one evidence file from `AUTOCLIP_HOME/appeals/` with the OS default viewer.
#[tauri::command]
pub(crate) async fn appeal_open_file(app: tauri::AppHandle, path: String) -> Value {
    use tauri_plugin_opener::OpenerExt;

    let trimmed = path.trim();
    if trimmed.is_empty() || trimmed.contains('\0') {
        return bad("file path");
    }
    let root = autoclip_home().join("appeals");
    let canon_file = match check_appeal_open_path(&root, Path::new(trimmed)) {
        Ok(file) => file,
        Err((code, message)) => return refuse(code, message),
    };
    match app.opener().open_path(canon_file.to_string_lossy().as_ref(), None::<&str>) {
        Ok(()) => json!({"ok": true}),
        Err(e) => refuse("open_failed", &format!("Could not open that file: {e}")),
    }
}

/* ---------- who does the AI work: one setting for the editor and the bot ---------- */

fn settings_file() -> PathBuf {
    home_dir().join("app-settings.json")
}

/// The person's choice, else what the sign-in stored: publik, or their own Gemini key.
fn engine_now() -> String {
    let saved = std::fs::read_to_string(settings_file())
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .and_then(|v| v["engine"].as_str().map(String::from))
        .filter(|e| ENGINES.contains(&e.as_str()));
    saved.unwrap_or_else(|| match crate::publik::resolve_provider(None) {
        crate::publik::Provider::Publik { .. } => "publik".into(),
        _ => "gemini".into(),
    })
}

fn engine_answer(bot: Option<Value>) -> Value {
    json!({
        "ok": true,
        "engine": engine_now(),
        "claude_installed": find_program("claude").is_some(),
        "has_gemini_key": crate::read_secrets()["gemini_api_key"].as_str().is_some_and(|k| !k.is_empty()),
        "bot": bot,
    })
}

#[tauri::command]
pub(crate) fn ai_engine() -> Value {
    engine_answer(None)
}

/// The choice the bot has not heard yet, because it was not ready.
fn engine_waiting() -> Option<String> {
    let saved: Value = serde_json::from_str(&std::fs::read_to_string(settings_file()).ok()?).ok()?;
    let engine = saved["engine"].as_str().filter(|e| ENGINES.contains(e))?;
    (saved["tell_bot"] == true).then(|| engine.to_string())
}

/// The bot could not be reached at all, which is not a no from the bot.
fn bot_not_ready(answer: &Value) -> bool {
    matches!(
        answer["code"].as_str(),
        Some("bot_missing" | "bot_preparing" | "bot_setup_failed" | "bot_broken" | "bot_timeout")
    )
}

/// One AI for the editor and the bot (UX72): a refused choice leaves both as they were, a choice the
/// bot cannot hear yet is kept and told to it first thing. The answer is the bot's own.
/// Choices are carried out one after the other, so the last one made is the one that is kept.
async fn choose_engine(engine: &str) -> Result<Value, Value> {
    static ONE_AT_A_TIME: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
    let _turn = ONE_AT_A_TIME.lock().await;
    let before = std::fs::read_to_string(settings_file()).ok();
    save_engine(engine, true)?;
    let bot = run_verb(words(&["set-llm", "--engine", engine])).await;
    if bot["ok"] == true {
        save_engine(engine, false)?;
        return Ok(bot);
    }
    if bot_not_ready(&bot) {
        return Ok(bot);
    }
    let _ = match before {
        Some(text) => std::fs::write(settings_file(), text),
        None => std::fs::remove_file(settings_file()),
    };
    publik_gate::set_engine_choice(&engine_now());
    Err(bot)
}

/// Stores the choice and keeps the publik pay choice in step.
fn save_engine(engine: &str, tell_bot: bool) -> Result<(), Value> {
    let dir = home_dir();
    let mut saved = json!({"engine": engine});
    if tell_bot {
        saved["tell_bot"] = json!(true);
    }
    if std::fs::create_dir_all(&dir)
        .and_then(|_| std::fs::write(settings_file(), saved.to_string()))
        .is_err()
    {
        return Err(refuse("not_saved", "The choice could not be saved."));
    }
    publik_gate::set_engine_choice(engine);
    Ok(())
}

/// The same as `bot_app` with `set-llm`, answered with the whole setting.
#[tauri::command]
pub(crate) async fn ai_engine_set(engine: String) -> Value {
    if !ENGINES.contains(&engine.as_str()) {
        return bad("engine");
    }
    match choose_engine(&engine).await {
        Ok(bot) => engine_answer(Some(bot)),
        Err(answer) => answer,
    }
}

/* ---------- what the screens read ---------- */

fn desk_ok(source: &str, status: Value) -> Value {
    json!({"ok": true, "source": source, "status": status})
}

/// The local bot when it has an account on this computer, else the owner's remote status file
/// when that is set up, else an empty state.
#[tauri::command]
pub(crate) async fn desk_read() -> Value {
    let local = app_verb(words(&["status"])).await;
    let has_accounts = local["accounts"].as_array().is_some_and(|a| !a.is_empty());
    if local["ok"] == true && has_accounts && local["desk"].is_object() {
        return desk_ok("local", local["desk"].clone());
    }
    let remote = tauri::async_runtime::spawn_blocking(|| match python_command("autoclip.desk", &[]) {
        Ok(cmd) => run_json(cmd, REMOTE_LIMIT),
        Err(answer) => answer,
    })
    .await
    .unwrap_or_else(|_| refuse("bot_broken", "The bot gave no answer."));
    let is_pasted = |row: &Value| row["source"].as_str().and_then(pasted_market_host).is_some();
    if local["ok"] == true && local["desk"]["campaigns"].as_array().is_some_and(|rows| rows.iter().any(is_pasted)) {
        if remote["ok"] == true {
            let mut remote = remote;
            if let Some(rows) = remote["status"]["campaigns"].as_array_mut() {
                for row in local["desk"]["campaigns"].as_array().into_iter().flatten().filter(|row| is_pasted(row)) {
                    rows.retain(|existing| {
                        !(row["key"].is_string() && existing["key"] == row["key"])
                            && !(row["id"].as_str().is_some_and(|id| !id.starts_with('<'))
                                && existing["id"] == row["id"])
                    });
                    rows.push(row.clone());
                }
                return remote;
            }
        }
        return desk_ok("local", local["desk"].clone());
    }
    pick_desk(local, remote)
}

fn pick_desk(local: Value, remote: Value) -> Value {
    if remote["ok"] == true {
        return remote;
    }
    let message = |v: &Value| v["message"].as_str().or(v["error"].as_str()).unwrap_or("The bot could not be read.").to_string();
    // A remote file that is set up and fails is worth saying. So is a local bot that fails.
    if remote["error"].is_string() && remote["message"].is_string() && remote["error"] != "not_set_up" {
        return remote;
    }
    if local["ok"] == true {
        return json!({"ok": false, "error": "no_accounts", "message": "Connect an account to start."});
    }
    json!({"ok": false, "error": local["code"].as_str().unwrap_or("bot_broken"), "message": message(&local)})
}


#[cfg(test)]
mod tests {
    use super::*;

    fn s(items: &[&str]) -> Vec<String> {
        items.iter().map(|v| (*v).to_string()).collect()
    }

    #[test]
    fn ux73_launcher_text_unix_quotes_spaces_single_quotes_and_percents() {
        let mut cmd = Command::new("/tmp/My Bot's 100% Dir/venv/bin/python");
        cmd.current_dir("/tmp/O'Reilly's 50% Clips/work dir")
            .env("AUTOCLIP_HOME", "/tmp/My Bot's 100% Dir/home data")
            .env("PYTHONPATH", "/tmp/A'B %TEMP% Dir/src");

        let out = launcher_text(&cmd, false);
        assert!(out.starts_with("#!/bin/sh\n"), "missing shebang: {out}");
        assert!(
            out.contains("export AUTOCLIP_HOME='/tmp/My Bot'\\''s 100% Dir/home data'\n"),
            "bad AUTOCLIP_HOME quoting: {out}"
        );
        assert!(
            out.contains("export PYTHONPATH='/tmp/A'\\''B %TEMP% Dir/src'\n"),
            "bad PYTHONPATH quoting: {out}"
        );
        assert!(
            out.contains("cd '/tmp/O'\\''Reilly'\\''s 50% Clips/work dir' || exit 1\n"),
            "bad cd quoting: {out}"
        );
        assert!(
            out.ends_with("exec '/tmp/My Bot'\\''s 100% Dir/venv/bin/python' -m autoclip \"$@\"\n"),
            "bad exec line: {out}"
        );
    }

    #[test]
    fn ux73_launcher_text_windows_escapes_percents_and_preserves_spaces_and_single_quotes() {
        let mut cmd = Command::new(r"C:\Users\O'Connor 100% Team\My Bot\python.exe");
        cmd.current_dir(r"C:\Users\O'Connor 100% Team\Work Dir")
            .env("AUTOCLIP_HOME", r"C:\Users\O'Connor 100% Team\%USERPROFILE% Data\home")
            .env("PYTHONPATH", r"C:\Users\O'Connor 100% Team\50% Off\src");

        let out = launcher_text(&cmd, true);
        assert!(out.starts_with("@echo off\r\nchcp 65001 >nul\r\nsetlocal\r\n"), "bad header: {out}");
        assert!(
            out.contains("set \"AUTOCLIP_HOME=C:\\Users\\O'Connor 100%% Team\\%%USERPROFILE%% Data\\home\"\r\n"),
            "bad AUTOCLIP_HOME escaping: {out}"
        );
        assert!(
            out.contains("set \"PYTHONPATH=C:\\Users\\O'Connor 100%% Team\\50%% Off\\src\"\r\n"),
            "bad PYTHONPATH escaping: {out}"
        );
        assert!(
            out.contains("cd /d \"C:\\Users\\O'Connor 100%% Team\\Work Dir\"\r\n"),
            "bad cd /d escaping: {out}"
        );
        assert!(
            out.ends_with("\"C:\\Users\\O'Connor 100%% Team\\My Bot\\python.exe\" -m autoclip %*\r\n"),
            "bad invoke line: {out}"
        );
    }

    #[cfg(not(windows))]
    #[test]
    fn ux73_launcher_runs_with_sh_and_delivers_exact_args_and_env_to_standin_program() {
        use std::os::unix::fs::PermissionsExt;

        let uniq = format!(
            "ux73-launcher-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        );
        let root = std::env::temp_dir().join(uniq).join("My Bot's 100% Dir");
        let work_dir = root.join("O'Reilly's 50% Work Dir");
        let home_dir = root.join("Home's 75% Folder");
        let src_dir = root.join("Src's %PATH% Folder");
        std::fs::create_dir_all(&work_dir).unwrap();
        std::fs::create_dir_all(&home_dir).unwrap();
        std::fs::create_dir_all(&src_dir).unwrap();

        let standin = root.join("fake python's 100%.sh");
        let standin_body = concat!(
            "#!/bin/sh\n",
            "printf 'PWD=%s\\n' \"$PWD\"\n",
            "printf 'AUTOCLIP_HOME=%s\\n' \"$AUTOCLIP_HOME\"\n",
            "printf 'PYTHONPATH=%s\\n' \"$PYTHONPATH\"\n",
            "for a in \"$@\"; do\n",
            "  printf 'ARG=%s\\n' \"$a\"\n",
            "done\n",
        );
        std::fs::write(&standin, standin_body).unwrap();
        std::fs::set_permissions(&standin, std::fs::Permissions::from_mode(0o755)).unwrap();

        let mut cmd = Command::new(&standin);
        cmd.current_dir(&work_dir)
            .env("AUTOCLIP_HOME", &home_dir)
            .env("PYTHONPATH", &src_dir);

        let launcher = root.join("autoclip launcher's 100%.sh");
        std::fs::write(&launcher, launcher_text(&cmd, false)).unwrap();
        std::fs::set_permissions(&launcher, std::fs::Permissions::from_mode(0o755)).unwrap();

        let passed = [
            "app",
            "caption-set",
            "--title",
            "It's 100% a \"great\" clip",
            "--caption",
            "$HOME won't expand; two  spaces & 50% off",
        ];
        let run = Command::new("sh")
            .arg(&launcher)
            .args(passed)
            .output()
            .expect("sh launcher failed to spawn");
        assert!(
            run.status.success(),
            "launcher exited {:?}, stderr: {}",
            run.status.code(),
            String::from_utf8_lossy(&run.stderr)
        );

        let stdout = String::from_utf8(run.stdout).unwrap();
        let mut got_pwd = None;
        let mut got_home = None;
        let mut got_pypath = None;
        let mut got_args = Vec::new();
        for line in stdout.lines() {
            if let Some(v) = line.strip_prefix("PWD=") {
                got_pwd = Some(v.to_string());
            } else if let Some(v) = line.strip_prefix("AUTOCLIP_HOME=") {
                got_home = Some(v.to_string());
            } else if let Some(v) = line.strip_prefix("PYTHONPATH=") {
                got_pypath = Some(v.to_string());
            } else if let Some(v) = line.strip_prefix("ARG=") {
                got_args.push(v.to_string());
            }
        }

        let want_pwd = std::fs::canonicalize(&work_dir).unwrap();
        let got_pwd_canon = std::fs::canonicalize(got_pwd.as_deref().unwrap_or("")).unwrap();
        assert_eq!(got_pwd_canon, want_pwd);
        assert_eq!(got_home.as_deref(), Some(home_dir.to_string_lossy().as_ref()));
        assert_eq!(got_pypath.as_deref(), Some(src_dir.to_string_lossy().as_ref()));

        let mut want_args = vec!["-m".to_string(), "autoclip".to_string()];
        want_args.extend(passed.iter().map(|v| (*v).to_string()));
        assert_eq!(got_args, want_args);

        let _ = std::fs::remove_dir_all(root.parent().unwrap());
    }

    #[test]
    fn ux75_checked_accepts_signin_pick_without_platform_and_refuses_other_non_youtube_channel_ids() {
        let minimal = s(&[
            "--session",
            "sess-1234",
            "--channel-id",
            "UCaaaaaaaaaaaaaaaaaaaaaa",
        ]);
        assert!(checked("account-signin-pick", &minimal).is_ok());

        let with_handle = s(&[
            "--session",
            "sess-1234",
            "--channel-id",
            "UCaaaaaaaaaaaaaaaaaaaaaa",
            "--handle",
            "@studio.daily",
        ]);
        assert!(checked("account-signin-pick", &with_handle).is_ok());

        let bad_channel = s(&["--session", "sess-1234", "--channel-id", "not-valid"]);
        assert!(checked("account-signin-pick", &bad_channel).is_err());

        let add_ig = s(&[
            "--platform",
            "instagram",
            "--handle",
            "@ig.user",
            "--channel-id",
            "UCaaaaaaaaaaaaaaaaaaaaaa",
        ]);
        assert_eq!(checked("account-add", &add_ig), Err("channel id"));

        let add_yt = s(&[
            "--platform",
            "youtube",
            "--handle",
            "@yt.user",
            "--channel-id",
            "UCaaaaaaaaaaaaaaaaaaaaaa",
        ]);
        assert!(checked("account-add", &add_yt).is_ok());
    }
}
