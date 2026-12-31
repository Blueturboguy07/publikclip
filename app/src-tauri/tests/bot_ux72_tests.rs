//! Headless Rust integration tests for UX72 ("one AI for the editor and the bot")
//! using a real stand-in executable script as the bot process (`project/.venv/bin/python`).
//! Zero edits to product code: loads `../src/bot.rs` directly via `#[path = "../src/bot.rs"]`.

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
            home: std::env::temp_dir().join("publikclip-ux72-init"),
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
}

impl Env {
    fn new(tag: &str) -> Self {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let root = std::env::temp_dir().join(format!(
            "publikclip-ux72-{tag}-{}-{nanos}",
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

        // Real stand-in executable invoked by bot.rs as `<project>/.venv/bin/python -m autoclip.app ...`
        let script_path = venv_bin.join("python");
        let script = format!(
            r#"#!/usr/bin/env python3
import json, os, sys, time

CFG = {cfg:?}
LOG = {log:?}

argv = sys.argv[1:]
# Strip leading "-m autoclip" and optional "app" subcommand
if len(argv) >= 2 and argv[0] == "-m":
    argv = argv[2:]
if argv and argv[0] == "app":
    argv = argv[1:]
verb = argv[0] if argv else ""
rest = argv[1:]

engine = None
for i, tok in enumerate(rest):
    if tok == "--engine" and i + 1 < len(rest):
        engine = rest[i + 1]

with open(LOG, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"verb": verb, "args": rest, "engine": engine}}) + "\n")

with open(CFG, "r", encoding="utf-8") as fh:
    cfg = json.load(fh)

# Optional blocking gate for slow concurrent choice tests
gates = cfg.get("gates", {{}})
if verb == "set-llm" and engine in gates:
    g = gates[engine]
    started = g.get("started")
    release = g.get("release")
    if started:
        with open(started, "w", encoding="utf-8") as sf:
            sf.write("started\n")
    if release:
        deadline = time.time() + 15.0
        while not os.path.exists(release) and time.time() < deadline:
            time.sleep(0.02)

if cfg.get("crash"):
    sys.stderr.write("stand-in crash\n")
    sys.exit(2)

if verb == "set-llm":
    per = cfg.get("per_engine", {{}})
    resp = per.get(engine, cfg.get("set_llm"))
    if resp is None:
        resp = {{"ok": True, "engine": engine}}
    print(json.dumps(resp))
    sys.exit(0 if resp.get("ok") else 1)

verbs = cfg.get("verbs", {{}})
resp = verbs.get(verb, {{"ok": True, "verb": verb}})
print(json.dumps(resp))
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
        }
    }

    fn set_reachable(&self, reachable: bool) {
        let mut st = harness_state().lock().unwrap();
        st.project = if reachable {
            Some(self.project.clone())
        } else {
            None
        };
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

    fn settings_path(&self) -> PathBuf {
        self.home.join("app-settings.json")
    }

    fn read_settings(&self) -> Option<Value> {
        let raw = fs::read_to_string(self.settings_path()).ok()?;
        serde_json::from_str(&raw).ok()
    }

    fn stored_engine(&self) -> String {
        let v = self
            .read_settings()
            .unwrap_or_else(|| panic!("app-settings.json missing or invalid at {:?}", self.settings_path()));
        for k in ["ai_engine", "engine", "llm"] {
            if let Some(s) = v.get(k).and_then(|x| x.as_str()) {
                return s.to_string();
            }
        }
        panic!("no engine field in app-settings.json: {v}");
    }

    fn pay_choices(&self) -> Vec<String> {
        harness_state().lock().unwrap().pay_choices.clone()
    }

    fn current_pay_choice(&self) -> Option<String> {
        harness_state().lock().unwrap().pay_choices.last().cloned()
    }

    fn clear_pay_choices(&self) {
        harness_state().lock().unwrap().pay_choices.clear();
    }
}

impl Drop for Env {
    fn drop(&mut self) {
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

fn wait_for_file(path: &Path, timeout: Duration) {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if path.exists() {
            return;
        }
        std::thread::sleep(Duration::from_millis(15));
    }
    panic!("timed out waiting for marker file {}", path.display());
}

#[test]
fn ux72_refused_leaves_stored_engine_and_pay_choice_unchanged() {
    let _g = test_lock();
    let env = Env::new("refused");

    // Establish initial accepted choice "claude"
    env.set_config(json!({ "set_llm": { "ok": true, "engine": "claude" } }));
    let init = block_on(bot::ai_engine_set("claude".into()));
    assert_eq!(init["ok"], true, "initial set failed: {init}");
    assert_eq!(bot::ai_engine()["engine"], "claude");
    assert_eq!(env.current_pay_choice().as_deref(), Some("claude"));
    env.clear_calls();

    // Now bot refuses "ollama" via ai_engine_set
    env.set_config(json!({
        "set_llm": { "ok": false, "code": "refused", "error": "Ollama model missing" }
    }));
    let refused = block_on(bot::ai_engine_set("ollama".into()));
    assert_eq!(refused["ok"], false, "expected refusal, got: {refused}");
    assert!(
        refused.to_string().contains("Ollama model missing"),
        "refusal reason missing: {refused}"
    );
    assert_eq!(bot::ai_engine()["engine"], "claude");
    assert_eq!(env.stored_engine(), "claude");
    assert_eq!(
        env.current_pay_choice().as_deref(),
        Some("claude"),
        "pay choice must stay on claude after refusal, got history: {:?}",
        env.pay_choices()
    );

    // Also verify direct `bot_app("set-llm", ...)` refusal leaves stored choice & pay choice untouched
    let refused_verb = block_on(bot::bot_app("set-llm".into(), s(&["--engine", "gemini"])));
    assert_eq!(refused_verb["ok"], false, "expected refusal, got: {refused_verb}");
    assert_eq!(bot::ai_engine()["engine"], "claude");
    assert_eq!(env.stored_engine(), "claude");
    assert_eq!(env.current_pay_choice().as_deref(), Some("claude"));
}

#[test]
fn ux72_reachable_saves_choice_for_both_ai_engine_set_and_bot_app_set_llm() {
    let _g = test_lock();
    let env = Env::new("reachable");

    env.set_config(json!({}));
    let r1 = block_on(bot::ai_engine_set("claude".into()));
    assert_eq!(r1["ok"], true, "ai_engine_set failed: {r1}");
    assert_eq!(r1["engine"], "claude");
    assert_eq!(bot::ai_engine()["engine"], "claude");
    assert_eq!(env.stored_engine(), "claude");
    assert_eq!(env.current_pay_choice().as_deref(), Some("claude"));

    let calls = env.calls();
    assert_eq!(calls.len(), 1);
    assert_eq!(calls[0]["verb"], "set-llm");
    assert_eq!(calls[0]["engine"], "claude");

    // Now change via bot_app("set-llm", ["--engine", "gemini"])
    env.clear_calls();
    let r2 = block_on(bot::bot_app("set-llm".into(), s(&["--engine", "gemini"])));
    assert_eq!(r2["ok"], true, "bot_app set-llm failed: {r2}");
    assert_eq!(bot::ai_engine()["engine"], "gemini");
    assert_eq!(env.stored_engine(), "gemini");
    assert_eq!(env.current_pay_choice().as_deref(), Some("gemini"));
}

#[test]
fn ux72_not_reachable_then_reachable_keeps_choice_and_sends_before_next_verb() {
    let _g = test_lock();
    let env = Env::new("not-reachable");

    // Bot is missing / unreachable
    env.set_reachable(false);
    let kept = block_on(bot::ai_engine_set("gemini".into()));
    assert_eq!(kept["ok"], true, "not-reachable choice should be kept: {kept}");
    assert_eq!(kept["engine"], "gemini");
    assert_eq!(kept["bot"]["ok"], false);
    assert_eq!(kept["bot"]["code"], "bot_missing");
    assert_eq!(bot::ai_engine()["engine"], "gemini");
    assert_eq!(env.stored_engine(), "gemini");
    assert_eq!(env.current_pay_choice().as_deref(), Some("gemini"));
    assert!(env.calls().is_empty(), "bot should not have been spawned while missing");

    // Bot becomes reachable -> next verb of ANY kind must receive set-llm FIRST
    env.set_reachable(true);
    env.set_config(json!({}));
    let next = block_on(bot::bot_app("limits-get".into(), vec![]));
    assert_eq!(next["ok"], true, "limits-get should succeed: {next}");

    let calls = env.calls();
    assert_eq!(
        calls.len(),
        2,
        "expected set-llm followed by limits-get, got: {calls:?}"
    );
    assert_eq!(calls[0]["verb"], "set-llm");
    assert_eq!(calls[0]["engine"], "gemini");
    assert_eq!(calls[1]["verb"], "limits-get");

    // Subsequent verb must NOT redundantly re-send set-llm once accepted
    env.clear_calls();
    let after = block_on(bot::bot_app("limits-get".into(), vec![]));
    assert_eq!(after["ok"], true);
    let calls2 = env.calls();
    assert_eq!(calls2.len(), 1, "set-llm should not re-send after acceptance: {calls2:?}");
    assert_eq!(calls2[0]["verb"], "limits-get");
}

#[test]
fn ux72_bot_start_returns_refusal_instead_of_starting_while_pending_choice_not_accepted() {
    let _g = test_lock();
    let env = Env::new("bot-start-refuse");

    // Save choice while bot is not reachable (bot_broken via crashing process)
    env.set_config(json!({ "crash": true }));
    let kept = block_on(bot::ai_engine_set("ollama".into()));
    assert_eq!(kept["ok"], true, "choice should be kept on bot_broken: {kept}");
    assert_eq!(kept["bot"]["code"], "bot_broken");
    assert_eq!(bot::ai_engine()["engine"], "ollama");
    env.clear_calls();

    // Bot is now reachable, but REFUSES set-llm -> bot-start must return refusal and NOT start
    env.set_config(json!({
        "set_llm": { "ok": false, "code": "refused", "error": "Ollama daemon not running" }
    }));
    let start_refused = block_on(bot::bot_app("bot-start".into(), vec![]));
    assert_eq!(
        start_refused["ok"], false,
        "bot-start must return refusal when pending set-llm is refused: {start_refused}"
    );
    assert!(
        start_refused.to_string().contains("Ollama daemon not running"),
        "expected set-llm refusal reason in bot-start answer: {start_refused}"
    );
    let verbs: Vec<String> = env
        .calls()
        .iter()
        .map(|c| c["verb"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(
        verbs,
        vec!["set-llm".to_string()],
        "bot-start must NOT have been executed while set-llm was refused: {verbs:?}"
    );

    // Once set-llm is accepted, bot-start runs right after set-llm
    env.clear_calls();
    env.set_config(json!({}));
    let start_ok = block_on(bot::bot_app("bot-start".into(), vec![]));
    assert_eq!(start_ok["ok"], true, "bot-start should succeed after set-llm accepted: {start_ok}");
    let verbs2: Vec<String> = env
        .calls()
        .iter()
        .map(|c| c["verb"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(
        verbs2,
        vec!["set-llm".to_string(), "bot-start".to_string()]
    );
}

fn last_set_llm_engine(env: &Env) -> Option<String> {
    env.calls()
        .into_iter()
        .rev()
        .find(|c| c["verb"] == "set-llm")
        .and_then(|c| c["engine"].as_str().map(str::to_string))
}

#[test]
fn ux72_newer_choice_made_while_older_choice_waits_is_not_overwritten() {
    let _g = test_lock();
    let env = Env::new("newer-wins");

    let started_marker = env.root.join("ollama-started");
    let release_marker = env.root.join("ollama-release");
    env.set_config(json!({
        "gates": {
            "ollama": {
                "started": started_marker.to_string_lossy(),
                "release": release_marker.to_string_lossy()
            }
        },
        "per_engine": {
            "ollama": { "ok": true, "engine": "ollama" },
            "claude": { "ok": true, "engine": "claude" }
        }
    }));

    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(4)
        .enable_all()
        .build()
        .unwrap();

    rt.block_on(async {
        let older = tokio::spawn(bot::ai_engine_set("ollama".into()));
        wait_for_file(&started_marker, Duration::from_secs(5));

        // Start newer choice without expecting it to finish before older
        let newer = tokio::spawn(bot::ai_engine_set("claude".into()));
        tokio::time::sleep(Duration::from_millis(200)).await;

        // Open the gate and await both choices
        fs::write(&release_marker, "go\n").unwrap();
        let older_res = older.await.unwrap();
        let newer_res = newer.await.unwrap();
        assert_eq!(older_res["ok"], true, "older choice failed: {older_res}");
        assert_eq!(newer_res["ok"], true, "newer choice failed: {newer_res}");

        assert_eq!(
            bot::ai_engine()["engine"],
            "claude",
            "ai_engine() must be the newer choice"
        );
        assert_eq!(
            env.stored_engine(),
            "claude",
            "app-settings.json must store the newer choice"
        );
        assert_eq!(
            last_set_llm_engine(&env).as_deref(),
            Some("claude"),
            "last set-llm received by bot must be the newer choice, calls={:?}",
            env.calls()
        );
    });
}

#[test]
fn ux72_three_choices_in_a_row_keep_third_choice_as_final() {
    let _g = test_lock();
    let env = Env::new("three-in-a-row");

    let g1_started = env.root.join("g1-started");
    let g1_release = env.root.join("g1-release");
    let g2_started = env.root.join("g2-started");
    let g2_release = env.root.join("g2-release");
    env.set_config(json!({
        "gates": {
            "ollama": {
                "started": g1_started.to_string_lossy(),
                "release": g1_release.to_string_lossy()
            },
            "gemini": {
                "started": g2_started.to_string_lossy(),
                "release": g2_release.to_string_lossy()
            }
        },
        "per_engine": {
            "ollama": { "ok": true, "engine": "ollama" },
            "gemini": { "ok": true, "engine": "gemini" },
            "claude": { "ok": true, "engine": "claude" }
        }
    }));

    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(4)
        .enable_all()
        .build()
        .unwrap();

    rt.block_on(async {
        let c1 = tokio::spawn(bot::ai_engine_set("ollama".into()));
        wait_for_file(&g1_started, Duration::from_secs(5));

        let c2 = tokio::spawn(bot::ai_engine_set("gemini".into()));
        tokio::time::sleep(Duration::from_millis(100)).await;
        fs::write(&g1_release, "go\n").unwrap();
        wait_for_file(&g2_started, Duration::from_secs(5));

        let c3 = tokio::spawn(bot::ai_engine_set("claude".into()));
        tokio::time::sleep(Duration::from_millis(200)).await;
        fs::write(&g2_release, "go\n").unwrap();

        let r1 = c1.await.unwrap();
        let r2 = c2.await.unwrap();
        let r3 = c3.await.unwrap();
        assert_eq!(r1["ok"], true, "first choice failed: {r1}");
        assert_eq!(r2["ok"], true, "second choice failed: {r2}");
        assert_eq!(r3["ok"], true, "third choice failed: {r3}");

        assert_eq!(bot::ai_engine()["engine"], "claude");
        assert_eq!(env.stored_engine(), "claude");
        assert_eq!(
            last_set_llm_engine(&env).as_deref(),
            Some("claude"),
            "last set-llm received by bot must be the third choice, calls={:?}",
            env.calls()
        );
    });
}

#[test]
fn ux72_older_refused_after_wait_leaves_newer_choice_active() {
    let _g = test_lock();
    let env = Env::new("older-refused");

    let started_marker = env.root.join("ollama-refused-started");
    let release_marker = env.root.join("ollama-refused-release");
    env.set_config(json!({
        "gates": {
            "ollama": {
                "started": started_marker.to_string_lossy(),
                "release": release_marker.to_string_lossy()
            }
        },
        "per_engine": {
            "ollama": { "ok": false, "code": "refused", "error": "Ollama refused after wait" },
            "claude": { "ok": true, "engine": "claude" }
        }
    }));

    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(4)
        .enable_all()
        .build()
        .unwrap();

    rt.block_on(async {
        let older = tokio::spawn(bot::ai_engine_set("ollama".into()));
        wait_for_file(&started_marker, Duration::from_secs(5));

        let newer = tokio::spawn(bot::ai_engine_set("claude".into()));
        tokio::time::sleep(Duration::from_millis(200)).await;

        fs::write(&release_marker, "go\n").unwrap();
        let older_res = older.await.unwrap();
        let newer_res = newer.await.unwrap();
        assert_eq!(older_res["ok"], false, "older choice should be refused: {older_res}");
        assert_eq!(newer_res["ok"], true, "newer choice should succeed: {newer_res}");

        assert_eq!(bot::ai_engine()["engine"], "claude");
        assert_eq!(env.stored_engine(), "claude");
        assert_eq!(
            last_set_llm_engine(&env).as_deref(),
            Some("claude"),
            "last set-llm received by bot must be the newer choice, calls={:?}",
            env.calls()
        );
    });
}

#[test]
fn ux72_damaged_app_settings_json_is_handled_without_panic_or_corruption() {
    let _g = test_lock();
    let env = Env::new("damaged-json");

    // Write damaged / truncated JSON to app-settings.json
    fs::write(env.settings_path(), "{ \"ai_engine\": \"claude\", CORRUPT!!!").unwrap();

    // Reading engine must fall back cleanly to a valid engine without panicking
    let read_res = bot::ai_engine();
    assert_eq!(read_res["ok"], true);
    let fallback = read_res["engine"].as_str().unwrap_or("");
    assert!(
        ["publik", "claude", "gemini", "ollama"].contains(&fallback),
        "expected valid fallback engine on damaged json, got: {read_res}"
    );

    // Refused switch on damaged file must STILL return ok: false
    env.set_config(json!({
        "set_llm": { "ok": false, "code": "refused", "error": "Refused on damaged settings" }
    }));
    let refused = block_on(bot::ai_engine_set("ollama".into()));
    assert_eq!(refused["ok"], false, "expected refusal on damaged settings: {refused}");

    // Accepted switch on damaged file must recover cleanly: either write valid JSON with "claude"
    // or return a structured error (never panic, and never claim ok: true while leaving broken JSON)
    env.set_config(json!({}));
    let saved = block_on(bot::ai_engine_set("claude".into()));
    assert_eq!(
        saved["ok"], true,
        "saving a valid choice over a damaged app-settings.json should recover cleanly, got: {saved}"
    );
    assert_eq!(bot::ai_engine()["engine"], "claude");
    assert_eq!(env.stored_engine(), "claude");
}
