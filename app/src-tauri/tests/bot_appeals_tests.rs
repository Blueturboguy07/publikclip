//! Rust guard integration tests for the Appeals bridge boundary in `src/bot.rs`.
//! Uses `#[path = "../src/bot.rs"] mod bot;` with zero edits to product code.
//! Because `autoclip_available()` returns `Err`, any input ACCEPTED by `checked()` reaches the
//! bot-presence step and returns `code != "bad_input"`, while any input REJECTED by `checked()`
//! returns `ok: false, code: "bad_input"` immediately before spawning.

#![allow(dead_code)]

use serde_json::{json, Value};
use std::path::PathBuf;
use std::process::Command;

#[path = "../src/bot.rs"]
mod bot;

fn dirs_home() -> PathBuf {
    std::env::var_os("HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("/tmp"))
}

fn autoclip_home() -> PathBuf {
    match std::env::var("AUTOCLIP_HOME") {
        Ok(custom) if !custom.trim().is_empty() => PathBuf::from(custom),
        _ => dirs_home().join(".autoclip"),
    }
}

fn home_dir() -> PathBuf {
    std::env::temp_dir().join("publikclip-test-home")
}

fn packaged_resources() -> PathBuf {
    home_dir().join("resources")
}

fn packaged_uv() -> PathBuf {
    home_dir().join("uv")
}

fn autoclip_available() -> Result<PathBuf, String> {
    Err("guard-test-no-spawn".into())
}

fn quiet_command(program: &str) -> Command {
    Command::new(program)
}

fn read_secrets() -> Value {
    json!({})
}

mod publik_gate {
    pub fn set_engine_choice(_engine: &str) {}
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

fn s(items: &[&str]) -> Vec<String> {
    items.iter().map(|x| (*x).to_string()).collect()
}

fn run_bot(verb: &str, args: &[&str]) -> Value {
    let rt = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    rt.block_on(bot::bot_app(verb.to_string(), s(args)))
}

fn assert_accepted_by_guard(verb: &str, args: &[&str]) {
    let res = run_bot(verb, args);
    assert_eq!(res["ok"], false, "expected stubbed no-spawn error, got {res}");
    assert_ne!(
        res["code"], "bad_input",
        "guard unexpectedly rejected verb={verb:?} args={args:?}: {res}"
    );
}

fn assert_rejected_by_guard(verb: &str, args: &[&str]) {
    let res = run_bot(verb, args);
    assert_eq!(res["ok"], false, "expected refusal for verb={verb:?} args={args:?}");
    assert_eq!(
        res["code"], "bad_input",
        "expected bad_input for verb={verb:?} args={args:?}, got {res}"
    );
}

#[test]
fn accepts_valid_appeal_verbs_and_args() {
    assert_accepted_by_guard("appeals-list", &[]);
    for verb in ["appeal-show", "appeal-send", "appeal-skip"] {
        assert_accepted_by_guard(verb, &["--id", "sub_2026-01.abc:1@yt"]);
    }
    for mode in ["auto", "ask", "off"] {
        assert_accepted_by_guard("appeals-settings-set", &["--mode", mode]);
    }
    assert_accepted_by_guard("appeals-settings-set", &["--mode", "ask", "--about", "Short clips"]);
    assert_accepted_by_guard("appeals-settings-set", &["--about", ""]);
}

#[test]
fn rejects_unknown_verbs_and_bad_flags() {
    for verb in [
        "",
        "appeal-delete",
        "appeal-edit",
        "appeal_send",
        "APPEALS-LIST",
        "appeals-list; id",
        "appeal-send && rm -rf /",
        "--help",
        "-h",
    ] {
        assert_rejected_by_guard(verb, &[]);
    }

    assert_rejected_by_guard("appeals-list", &["--id", "sub-1"]);
    assert_rejected_by_guard("appeal-send", &["--id", "sub-1", "--force"]);
    assert_rejected_by_guard("appeal-show", &["--id", "sub-1", "--id", "sub-2"]);

    assert_rejected_by_guard("appeal-show", &[]);
    assert_rejected_by_guard("appeal-send", &[]);
    assert_rejected_by_guard("appeal-skip", &[]);
    assert_rejected_by_guard("appeals-settings-set", &[]);
    assert_rejected_by_guard("appeal-send", &["--id"]);
}

#[test]
fn rejects_odd_ids_and_shell_or_path_injections() {
    let long_id = "a".repeat(201);
    let odd_ids = [
        "",
        " ",
        ".",
        "..",
        "...",
        "-sub",
        "--force",
        "sub 1",
        "sub\t1",
        "sub/1",
        "sub\\1",
        "../accounts.yaml",
        "sub/../../state.db",
        "sub;id",
        "sub&id",
        "sub|cmd",
        "sub$HOME",
        "sub`id`",
        "sub'1",
        "sub\"1",
        "sub\nid",
        "sub\rid",
        "sub\0id",
        "sub?a=1",
        "sub*glob",
        long_id.as_str(),
    ];
    for id in odd_ids {
        for verb in ["appeal-show", "appeal-send", "appeal-skip"] {
            assert_rejected_by_guard(verb, &["--id", id]);
        }
    }
}

#[test]
fn validates_appeal_mode_and_about_line() {
    for bad_mode in ["", "yes", "manual", "AUTO", "OFF", "-auto", "auto;id"] {
        assert_rejected_by_guard("appeals-settings-set", &["--mode", bad_mode]);
    }

    let ok_240 = "a".repeat(240);
    let too_long = "a".repeat(241);
    assert_accepted_by_guard("appeals-settings-set", &["--about", &ok_240]);
    assert_rejected_by_guard("appeals-settings-set", &["--about", &too_long]);
    assert_rejected_by_guard("appeals-settings-set", &["--about", "-starts-with-dash"]);
    assert_rejected_by_guard("appeals-settings-set", &["--about", "line1\nline2"]);
    assert_rejected_by_guard("appeals-settings-set", &["--about", "line1\rline2"]);
    assert_rejected_by_guard("appeals-settings-set", &["--about", "tab\there"]);
    assert_rejected_by_guard("appeals-settings-set", &["--about", "nul\0byte"]);
}

/// Converted R1 reproducer: dot-only ids and pipe characters are rejected.
#[test]
fn fault_id_ok_must_reject_dotdot_and_pipe() {
    for bad in [".", "..", "...", "sub|cmd"] {
        assert_rejected_by_guard("appeal-send", &["--id", bad]);
    }
}

/// Converted R2 reproducer: AP9 mode "off" is accepted by Rust guard.
#[test]
fn fault_appeal_mode_off_should_be_accepted() {
    assert_accepted_by_guard("appeals-settings-set", &["--mode", "off"]);
}
