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
use std::io::{BufRead, BufReader, Read};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use crate::{autoclip_available, autoclip_home, home_dir, packaged_resources, packaged_uv, publik_gate, quiet_command};

const PLATFORMS: [&str; 3] = ["youtube", "instagram", "tiktok"];
pub(crate) const ENGINES: [&str; 4] = ["publik", "claude", "gemini", "ollama"];
const CLIP_ACTIONS: [&str; 5] = ["approve", "hold", "drop", "retry", "post_next"];
const CAMPAIGN_ACTIONS: [&str; 2] = ["work", "skip"];
const CALL_LIMIT: Duration = Duration::from_secs(25);
const REMOTE_LIMIT: Duration = Duration::from_secs(35);

/* ---------- checks ---------- */

/// An account, clip or campaign id as the bot prints it. Never empty, never a flag.
fn id_ok(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 200
        && !id.starts_with('-')
        && id.chars().all(|c| c.is_alphanumeric() || "._:-|@".contains(c))
}

fn handle_ok(handle: &str) -> bool {
    let h = handle.strip_prefix('@').unwrap_or(handle);
    !h.is_empty() && h.chars().count() <= 64 && !h.starts_with('-') && h.chars().all(|c| c.is_alphanumeric() || "._-".contains(c))
}

/// A YouTube channel id: UC and 22 more letters, digits, `_` or `-`.
fn channel_id_ok(id: &str) -> bool {
    id.len() == 24 && id.starts_with("UC") && id.chars().all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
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
    bot_env(&mut cmd);
    Ok(cmd)
}

/// A command for the older one-shot verbs (research, marketplace).
pub(crate) fn autoclip_command(args: &[String]) -> Result<Command, String> {
    python_command("autoclip", args).map_err(|v| v["error"].as_str().unwrap_or("The bot is not available.").to_string())
}

/// Runs the command and returns the last line of its output that is a JSON object. A process
/// the bot leaves behind (the loop) may hold the pipe open: only the bot's own exit is waited for.
fn run_json(mut cmd: Command, limit: Duration) -> Value {
    let mut child = match cmd.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped()).spawn() {
        Ok(c) => c,
        Err(e) => return refuse("bot_broken", &format!("The bot could not start: {e}")),
    };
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
                let _ = child.kill();
                let _ = child.wait();
                return refuse("bot_timeout", "The bot did not answer in time.");
            }
        }
    }
    let _ = done_rx.recv_timeout(Duration::from_secs(2));
    let answer = found.lock().ok().and_then(|mut s| s.take());
    answer.unwrap_or_else(|| refuse("bot_broken", "The bot gave no answer."))
}

fn json_line(line: &str) -> Option<Value> {
    let line = line.trim();
    if !line.starts_with('{') {
        return None;
    }
    serde_json::from_str::<Value>(line).ok().filter(Value::is_object)
}

/// `autoclip app <args>`, off the window's thread.
async fn app_verb(args: Vec<String>) -> Value {
    let task = tauri::async_runtime::spawn_blocking(move || {
        let mut full = vec!["app".to_string()];
        full.extend(args);
        match python_command("autoclip", &full) {
            Ok(cmd) => run_json(cmd, CALL_LIMIT),
            Err(answer) => answer,
        }
    });
    task.await.unwrap_or_else(|_| refuse("bot_broken", "The bot gave no answer."))
}

fn words(items: &[&str]) -> Vec<String> {
    items.iter().map(|s| s.to_string()).collect()
}

/* ---------- commands ---------- */

/// The flags each verb takes: name, and whether it must be there. `purge` is a switch.
fn flags_of(verb: &str) -> Option<&'static [(&'static str, bool)]> {
    Some(match verb {
        "status" | "bot-start" | "bot-stop" | "browser-status" | "browser-install" | "next" => &[],
        "account-add" => &[("--platform", true), ("--handle", true), ("--channel-id", false)],
        "account-connect" | "account-check" | "clip-job" => &[("--id", true)],
        "account-set" => &[("--id", true), ("--active", false), ("--posting", false)],
        "account-remove" => &[("--id", true), ("--purge", false)],
        "account-signin-start" => &[("--platform", true), ("--id", false)],
        "account-signin-status" | "account-signin-cancel" => &[("--session", true)],
        "account-signin-pick" => &[("--session", true), ("--channel-id", true), ("--handle", false)],
        "set-llm" => &[("--engine", true)],
        "clip-set" => &[("--id", true), ("--action", true), ("--account", false)],
        "campaign-set" => &[("--id", true), ("--action", true)],
        _ => return None,
    })
}

fn value_ok(verb: &str, flag: &str, value: &str) -> bool {
    match flag {
        "--platform" => PLATFORMS.contains(&value),
        "--handle" => handle_ok(value),
        "--channel-id" => channel_id_ok(value),
        "--id" | "--account" | "--session" => id_ok(value),
        "--active" | "--posting" => value == "true" || value == "false",
        "--engine" => ENGINES.contains(&value),
        "--action" if verb == "clip-set" => CLIP_ACTIONS.contains(&value),
        "--action" => CAMPAIGN_ACTIONS.contains(&value),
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
        let value = if flag == "--purge" {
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
    if found.contains_key("--channel-id") && found.get("--platform") != Some(&"youtube") {
        return Err("channel id");
    }
    Ok(found)
}

/* ---------- commands ---------- */

/// `autoclip app <verb> <args>` for the screens. Only the verbs and values above get through.
#[tauri::command]
pub(crate) async fn bot_app(verb: String, args: Vec<String>) -> Value {
    let engine = match checked(&verb, &args) {
        Ok(found) => found.get("--engine").map(|e| e.to_string()),
        Err(what) => return bad(what),
    };
    // Who does the AI work is the app's setting too, and holds with no bot on this computer.
    if let Some(engine) = engine {
        return match save_engine(&engine) {
            Ok(()) => {
                let bot = app_verb(vec![verb, "--engine".into(), engine.clone()]).await;
                json!({"ok": true, "llm": engine, "bot": bot})
            }
            Err(answer) => answer,
        };
    }
    let mut full = vec![verb];
    full.extend(args);
    app_verb(full).await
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

/// Stores the choice and keeps the publik pay choice in step.
fn save_engine(engine: &str) -> Result<(), Value> {
    let dir = home_dir();
    if std::fs::create_dir_all(&dir)
        .and_then(|_| std::fs::write(settings_file(), json!({"engine": engine}).to_string()))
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
    if let Err(answer) = save_engine(&engine) {
        return answer;
    }
    let bot = app_verb(words(&["set-llm", "--engine", &engine])).await;
    engine_answer(Some(bot))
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
