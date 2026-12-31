//! Headless Rust integration tests for UX89 and UX96 using a stand-in bot executable.
//! Loads `../src/bot.rs` directly without modifying product code.

#![allow(dead_code)]

use serde_json::{json, Value};
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

#[path = "../src/bot.rs"]
mod bot;

struct HarnessState {
    home: PathBuf,
    project: Option<PathBuf>,
    pay_choices: Vec<String>,
}

fn harness_state() -> &'static Mutex<HarnessState> {
    static STATE: OnceLock<Mutex<HarnessState>> = OnceLock::new();
    STATE.get_or_init(|| {
        Mutex::new(HarnessState {
            home: std::env::temp_dir().join("publikclip-rv-init"),
            project: None,
            pay_choices: Vec::new(),
        })
    })
}

fn test_lock() -> std::sync::MutexGuard<'static, ()> {
    static LOCK: OnceLock<Mutex<()>> = OnceLock::new();
    LOCK.get_or_init(|| Mutex::new(()))
        .lock()
        .unwrap_or_else(|e| e.into_inner())
}

fn dirs_home() -> PathBuf {
    harness_state().lock().unwrap().home.clone()
}

fn autoclip_home() -> PathBuf {
    harness_state().lock().unwrap().home.join(".autoclip")
}

fn home_dir() -> PathBuf {
    harness_state().lock().unwrap().home.clone()
}

fn packaged_resources() -> PathBuf {
    home_dir().join("resources")
}

fn packaged_uv() -> PathBuf {
    home_dir().join("uv")
}

fn autoclip_available() -> Result<PathBuf, String> {
    match harness_state().lock().unwrap().project.clone() {
        Some(p) => Ok(p),
        None => Err("stand-in bot not installed".into()),
    }
}

fn quiet_command(program: &str) -> Command {
    Command::new(program)
}

fn read_secrets() -> Value {
    json!({})
}

mod publik_gate {
    pub fn set_engine_choice(engine: &str) {
        super::harness_state()
            .lock()
            .unwrap()
            .pay_choices
            .push(engine.to_string());
    }
}

mod publik {
    pub enum Provider {
        Publik { _unused: () },
        Other,
    }
    pub fn resolve_provider(_v: Option<&str>) -> Provider {
        Provider::Other
    }
}

struct Env {
    root: PathBuf,
    home: PathBuf,
    project: PathBuf,
    cfg_path: PathBuf,
    log_path: PathBuf,
    pid_files: Vec<PathBuf>,
}

impl Env {
    fn new(tag: &str) -> Self {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let root = std::env::temp_dir().join(format!(
            "publikclip-rv-{tag}-{}-{nanos}",
            std::process::id()
        ));
        let home = root.join("home");
        let project = root.join("project");
        let venv_bin = project.join(".venv").join("bin");
        fs::create_dir_all(&home).unwrap();
        fs::create_dir_all(&venv_bin).unwrap();

        let cfg_path = root.join("bot-config.json");
        let log_path = root.join("bot-calls.jsonl");
        fs::write(&cfg_path, "{}").unwrap();
        fs::write(&log_path, "").unwrap();

        let script_path = venv_bin.join("python");
        let script = format!(
            r#"#!/usr/bin/env python3
import json, os, subprocess, sys, time

CFG = {cfg:?}
LOG = {log:?}

argv = sys.argv[1:]
if len(argv) >= 2 and argv[0] == "-m":
    argv = argv[2:]
if argv and argv[0] == "app":
    argv = argv[1:]
verb = argv[0] if argv else ""
rest = argv[1:]

with open(LOG, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"verb": verb, "args": rest, "pid": os.getpid()}}) + "\n")

with open(CFG, "r", encoding="utf-8") as fh:
    cfg = json.load(fh)

spawn_rules = cfg.get("spawn", {{}})
if verb in spawn_rules:
    rule = spawn_rules[verb]
    bot_pid_file = rule.get("bot_pid_file")
    child_pid_file = rule.get("child_pid_file")
    if bot_pid_file:
        with open(bot_pid_file, "w", encoding="utf-8") as pf:
            pf.write(str(os.getpid()))
    child_code = (
        "import os, time; "
        f"open({{child_pid_file!r}}, 'w', encoding='utf-8').write(str(os.getpid())); "
        "time.sleep(300)"
    )
    popen_kwargs = {{
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }}
    if rule.get("new_session"):
        popen_kwargs["start_new_session"] = True
    subprocess.Popen([sys.executable, "-c", child_code], **popen_kwargs)
    deadline = time.time() + 5.0
    while child_pid_file and not os.path.exists(child_pid_file) and time.time() < deadline:
        time.sleep(0.02)
    if rule.get("hang"):
        time.sleep(300)
        sys.exit(0)
    resp = rule.get("response", {{"ok": True, "verb": verb}})
    print(json.dumps(resp), flush=True)
    sys.exit(0 if resp.get("ok") else 1)

verbs = cfg.get("verbs", {{}})
resp = verbs.get(verb, {{"ok": True, "verb": verb, "args": rest}})
print(json.dumps(resp), flush=True)
sys.exit(0 if resp.get("ok") else 1)
"#,
            cfg = cfg_path.to_string_lossy(),
            log = log_path.to_string_lossy(),
        );
        fs::write(&script_path, script).unwrap();
        let mut perms = fs::metadata(&script_path).unwrap().permissions();
        perms.set_mode(0o755);
        fs::set_permissions(&script_path, perms).unwrap();

        let mut st = harness_state().lock().unwrap();
        st.home = home.clone();
        st.project = Some(project.clone());
        st.pay_choices.clear();

        Self {
            root,
            home,
            project,
            cfg_path,
            log_path,
            pid_files: Vec::new(),
        }
    }

    fn track_pid_file(&mut self, name: &str) -> PathBuf {
        let p = self.root.join(name);
        self.pid_files.push(p.clone());
        p
    }

    fn set_config(&self, cfg: Value) {
        fs::write(&self.cfg_path, serde_json::to_string_pretty(&cfg).unwrap()).unwrap();
    }

    fn calls(&self) -> Vec<Value> {
        let raw = fs::read_to_string(&self.log_path).unwrap_or_default();
        raw.lines()
            .filter(|l| !l.trim().is_empty())
            .map(|l| serde_json::from_str(l).unwrap())
            .collect()
    }

    fn clear_calls(&self) {
        fs::write(&self.log_path, "").unwrap();
    }
}

fn read_pid(path: &Path) -> Option<u32> {
    fs::read_to_string(path).ok()?.trim().parse::<u32>().ok()
}

fn pid_alive(pid: u32) -> bool {
    let out = Command::new("ps")
        .args(["-o", "stat=", "-p", &pid.to_string()])
        .output();
    let Ok(out) = out else {
        return false;
    };
    if !out.status.success() {
        return false;
    }
    let stat = String::from_utf8_lossy(&out.stdout).trim().to_string();
    !stat.is_empty() && !stat.starts_with('Z')
}

fn wait_until_dead(pid: u32, timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if !pid_alive(pid) {
            return true;
        }
        std::thread::sleep(Duration::from_millis(40));
    }
    !pid_alive(pid)
}

fn force_kill(pid: u32) {
    let _ = Command::new("kill")
        .args(["-9", &pid.to_string()])
        .status();
}

impl Drop for Env {
    fn drop(&mut self) {
        for p in &self.pid_files {
            if let Some(pid) = read_pid(p) {
                if pid_alive(pid) {
                    force_kill(pid);
                }
            }
        }
        let _ = fs::remove_dir_all(&self.root);
    }
}

fn block_on<F: std::future::Future>(f: F) -> F::Output {
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()
        .unwrap()
        .block_on(f)
}

fn s(items: &[&str]) -> Vec<String> {
    items.iter().map(|x| (*x).to_string()).collect()
}

/// Reads `export type ClipAction = ...` from `app/src/editor/types.ts` so every
/// action declared in the UI type is tested automatically.
fn read_clip_actions_from_editor_types() -> Vec<String> {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../src/editor/types.ts");
    let content = fs::read_to_string(&path)
        .unwrap_or_else(|e| panic!("failed to read {}: {e}", path.display()));

    let mut decl = String::new();
    let mut collecting = false;
    for line in content.lines() {
        let trimmed = line.trim();
        if !collecting {
            if let Some(rest) = trimmed.strip_prefix("export type ClipAction") {
                collecting = true;
                decl.push_str(rest);
                decl.push('\n');
                if trimmed.contains('=') && !trimmed.ends_with('=') && !trimmed.ends_with('|') {
                    // May be a single-line declaration; check next line if union continues
                }
            }
        } else {
            if trimmed.is_empty()
                || trimmed.starts_with("export ")
                || trimmed.starts_with("interface ")
                || trimmed.starts_with("type ")
            {
                break;
            }
            decl.push_str(trimmed);
            decl.push('\n');
        }
    }

    let eq_idx = decl
        .find('=')
        .unwrap_or_else(|| panic!("ClipAction declaration missing '=' in {}", path.display()));
    let rhs = &decl[eq_idx + 1..];

    let mut actions = Vec::new();
    let mut chars = rhs.chars();
    while let Some(ch) = chars.next() {
        if ch == '\'' || ch == '"' {
            let quote = ch;
            let mut val = String::new();
            for c in chars.by_ref() {
                if c == quote {
                    break;
                }
                val.push(c);
            }
            if !val.is_empty() {
                actions.push(val);
            }
        }
    }

    assert!(
        !actions.is_empty(),
        "parsed zero ClipAction members from {}",
        path.display()
    );
    actions
}

#[test]
fn ux89_every_clip_action_from_editor_types_reaches_bot_and_made_up_action_does_not() {
    let _g = test_lock();
    let env = Env::new("ux89");
    env.set_config(json!({}));

    let actions = read_clip_actions_from_editor_types();
    assert!(
        actions.iter().any(|a| a == "approve"),
        "expected approve in ClipAction, parsed: {actions:?}"
    );

    for (idx, action) in actions.iter().enumerate() {
        env.clear_calls();
        let clip_id = format!("clip_rv_{idx}");
        let res = block_on(bot::bot_app(
            "clip-set".into(),
            s(&["--id", &clip_id, "--action", action]),
        ));
        assert_eq!(
            res["ok"], true,
            "UX89: ClipAction '{action}' did not pass app argument check: {res}"
        );

        let calls = env.calls();
        assert_eq!(
            calls.len(),
            1,
            "UX89: ClipAction '{action}' should have reached the bot exactly once, got: {calls:?}"
        );
        assert_eq!(calls[0]["verb"], "clip-set");
        assert_eq!(
            calls[0]["args"],
            json!(["--id", clip_id, "--action", action]),
            "UX89: unexpected args sent to bot for '{action}'"
        );
    }

    // Made-up actions must be rejected before spawning the bot.
    for fake_action in ["launch_rockets", "force_post", "made_up_action", ""] {
        env.clear_calls();
        let res = block_on(bot::bot_app(
            "clip-set".into(),
            s(&["--id", "clip_rv_bad", "--action", fake_action]),
        ));
        assert_eq!(
            res["ok"], false,
            "UX89: made-up action '{fake_action}' must be rejected, got: {res}"
        );
        assert!(
            env.calls().is_empty(),
            "UX89: made-up action '{fake_action}' must never reach the bot, calls: {:?}",
            env.calls()
        );
    }
}

#[test]
fn ux96_timed_out_call_stops_both_bot_and_child() {
    let _g = test_lock();
    let mut env = Env::new("ux96-stop");
    let bot_pid_file = env.track_pid_file("hang-bot.pid");
    let child_pid_file = env.track_pid_file("hang-child.pid");

    env.set_config(json!({
        "spawn": {
            "limits-get": {
                "bot_pid_file": bot_pid_file.to_string_lossy(),
                "child_pid_file": child_pid_file.to_string_lossy(),
                "hang": true
            }
        }
    }));

    let res = block_on(bot::bot_app("limits-get".into(), vec![]));
    assert_eq!(
        res["ok"], false,
        "UX96: hanging bot call must fail at time limit, got: {res}"
    );
    assert_eq!(
        res["code"], "bot_timeout",
        "UX96: expected bot_timeout code, got: {res}"
    );

    let bot_pid = read_pid(&bot_pid_file).expect("stand-in bot did not record its pid");
    let child_pid = read_pid(&child_pid_file).expect("stand-in child did not record its pid");
    assert_ne!(bot_pid, child_pid, "child must be a separate process");

    assert!(
        wait_until_dead(bot_pid, Duration::from_secs(3)),
        "UX96: hung stand-in bot pid {bot_pid} is still running after timeout"
    );
    assert!(
        wait_until_dead(child_pid, Duration::from_secs(3)),
        "UX96: child pid {child_pid} started by timed-out call is still running"
    );
}

#[test]
fn ux96_child_started_by_bot_start_stays_running() {
    let _g = test_lock();
    let mut env = Env::new("ux96-bot-start");

    // Case 1: bot-start spawns the long-lived posting bot and returns normally.
    let norm_bot_pid = env.track_pid_file("start-norm-bot.pid");
    let norm_child_pid = env.track_pid_file("start-norm-child.pid");
    env.set_config(json!({
        "spawn": {
            "bot-start": {
                "bot_pid_file": norm_bot_pid.to_string_lossy(),
                "child_pid_file": norm_child_pid.to_string_lossy(),
                "hang": false,
                "new_session": true,
                "response": { "ok": true, "running": true }
            }
        }
    }));

    let ok_res = block_on(bot::bot_app("bot-start".into(), vec![]));
    assert_eq!(ok_res["ok"], true, "UX96: bot-start should succeed: {ok_res}");
    let daemon_pid = read_pid(&norm_child_pid).expect("bot-start child pid missing");
    std::thread::sleep(Duration::from_millis(250));
    assert!(
        pid_alive(daemon_pid),
        "UX96: child pid {daemon_pid} started by bot-start must stay alive"
    );
    force_kill(daemon_pid);

    // Case 2: bot-start hangs past the time limit after spawning a child in its group;
    // the hung wrapper stops, while the child started by bot-start stays alive.
    let hang_bot_pid = env.track_pid_file("start-hang-bot.pid");
    let hang_child_pid = env.track_pid_file("start-hang-child.pid");
    env.set_config(json!({
        "spawn": {
            "bot-start": {
                "bot_pid_file": hang_bot_pid.to_string_lossy(),
                "child_pid_file": hang_child_pid.to_string_lossy(),
                "hang": true,
                "new_session": false
            }
        }
    }));

    let timeout_res = block_on(bot::bot_app("bot-start".into(), vec![]));
    assert_eq!(
        timeout_res["ok"], false,
        "UX96: hung bot-start should hit time limit: {timeout_res}"
    );
    assert_eq!(timeout_res["code"], "bot_timeout");

    let wrapper_pid = read_pid(&hang_bot_pid).expect("hung bot-start pid missing");
    let kept_child_pid = read_pid(&hang_child_pid).expect("hung bot-start child pid missing");
    assert!(
        wait_until_dead(wrapper_pid, Duration::from_secs(3)),
        "UX96: hung bot-start wrapper pid {wrapper_pid} should be stopped"
    );
    std::thread::sleep(Duration::from_millis(250));
    assert!(
        pid_alive(kept_child_pid),
        "UX96: child pid {kept_child_pid} started by bot-start must stay alive when bot-start times out"
    );
    force_kill(kept_child_pid);
}
