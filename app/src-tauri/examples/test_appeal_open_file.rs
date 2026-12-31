//! Main-thread Rust test harness for the real `bot::appeal_open_file` path containment guard.
//!
//! Compiles `src/bot.rs` directly via `#[path = "../src/bot.rs"]` with zero edits to product
//! code, builds a real `tauri::AppHandle<tauri::Wry>` on the OS main thread (required by
//! macOS `tao::EventLoop`), and verifies that `appeal_open_file` rejects:
//! - empty paths and NUL bytes
//! - missing appeals root folder
//! - paths outside `AUTOCLIP_HOME/appeals/`
//! - sibling prefix folder (`appeals-evil/...`)
//! - `..` parent traversal escaping `appeals/`
//! - directory targets inside `appeals/`
//! - file symlinks pointing outside `appeals/`
//! - directory symlinks pointing outside `appeals/`
//! - broken symlinks

#![allow(dead_code)]

use serde_json::{json, Value};
use std::path::PathBuf;
use std::process::Command;

#[path = "../src/bot.rs"]
mod bot;

fn dirs_home() -> PathBuf {
    std::env::var_os("HOME").map(PathBuf::from).unwrap_or_else(|| PathBuf::from("/tmp"))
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
    Err("not needed in path guard harness".into())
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

struct EmptyAssets;

impl tauri::Assets<tauri::Wry> for EmptyAssets {
    fn get(&self, _key: &tauri::utils::assets::AssetKey) -> Option<std::borrow::Cow<'_, [u8]>> {
        None
    }
    fn iter(&self) -> Box<tauri::utils::assets::AssetsIter<'_>> {
        Box::new(std::iter::empty())
    }
    fn csp_hashes(
        &self,
        _html_path: &tauri::utils::assets::AssetKey,
    ) -> Box<dyn Iterator<Item = tauri::utils::assets::CspHash<'_>> + '_> {
        Box::new(std::iter::empty())
    }
}

fn test_context() -> tauri::Context<tauri::Wry> {
    let config: tauri::Config =
        serde_json::from_str(r#"{"identifier":"com.publikclip.test"}"#).expect("test config");
    let pkg = tauri::PackageInfo {
        name: "publikclip-test".into(),
        version: "0.3.0".parse().unwrap(),
        authors: "test",
        description: "test",
        crate_name: "publikclip_app",
    };
    #[cfg(dev)]
    let auth = tauri::ipc::RuntimeAuthority::new(Default::default(), Default::default());
    #[cfg(not(dev))]
    let auth = tauri::ipc::RuntimeAuthority::new(Default::default());
    tauri::Context::new(
        config,
        Box::new(EmptyAssets),
        None,
        None,
        pkg,
        tauri::Pattern::Brownfield,
        auth,
        None,
    )
}

fn main() {
    let base = std::env::temp_dir().join(format!("publikclip-appeal-guard-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&base);
    let appeals_dir = base.join("appeals");
    let sub_dir = appeals_dir.join("sub-1");
    let evil_prefix_dir = base.join("appeals-evil");
    std::fs::create_dir_all(&evil_prefix_dir).unwrap();

    // Non-associated extensions so even under mutation R1 macOS never launches an editor app
    let outside_secret = base.join("accounts.noapp_test");
    std::fs::write(&outside_secret, "secret: true\n").unwrap();
    let prefix_secret = evil_prefix_dir.join("leak.noapp_test");
    std::fs::write(&prefix_secret, b"not-in-appeals").unwrap();

    let app = tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .build(test_context())
        .expect("build tauri app on main thread");
    let handle = app.handle().clone();

    let rt = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();

    std::env::set_var("AUTOCLIP_HOME", &base);

    let mut passed = 0usize;

    // 1. Empty path
    let res_empty = rt.block_on(bot::appeal_open_file(handle.clone(), "   ".into()));
    assert_eq!(res_empty["ok"], false, "empty path must fail");
    assert_eq!(res_empty["code"], "bad_input", "empty path code");
    passed += 1;

    // 2. NUL byte
    let res_nul = rt.block_on(bot::appeal_open_file(handle.clone(), "/tmp/a\0b.png".into()));
    assert_eq!(res_nul["ok"], false, "NUL byte must fail");
    assert_eq!(res_nul["code"], "bad_input", "NUL byte code");
    passed += 1;

    // 3. Missing appeals folder
    let res_no_root = rt.block_on(bot::appeal_open_file(
        handle.clone(),
        outside_secret.to_string_lossy().into_owned(),
    ));
    assert_eq!(res_no_root["ok"], false, "missing appeals root must fail");
    assert_eq!(res_no_root["code"], "not_found", "missing appeals root code");
    passed += 1;

    // Create appeals/sub-1/
    std::fs::create_dir_all(&sub_dir).unwrap();
    let inside_file = sub_dir.join("studio.pdf");
    std::fs::write(&inside_file, b"%PDF-1.4").unwrap();

    // 4. Direct path outside appeals/
    let res_outside = rt.block_on(bot::appeal_open_file(
        handle.clone(),
        outside_secret.to_string_lossy().into_owned(),
    ));
    assert_eq!(res_outside["ok"], false, "outside path must fail: {res_outside}");
    assert_eq!(res_outside["code"], "bad_input", "outside path code: {res_outside}");
    passed += 1;

    // 5. Sibling prefix folder (`appeals-evil/leak.noapp_test`)
    let res_prefix = rt.block_on(bot::appeal_open_file(
        handle.clone(),
        prefix_secret.to_string_lossy().into_owned(),
    ));
    assert_eq!(res_prefix["ok"], false, "sibling prefix path must fail: {res_prefix}");
    assert_eq!(res_prefix["code"], "bad_input", "sibling prefix code: {res_prefix}");
    passed += 1;

    // 6. ".." traversal escaping appeals/
    let dotdot = sub_dir.join("..").join("..").join("accounts.noapp_test");
    let res_dotdot = rt.block_on(bot::appeal_open_file(
        handle.clone(),
        dotdot.to_string_lossy().into_owned(),
    ));
    assert_eq!(res_dotdot["ok"], false, "dotdot path must fail: {res_dotdot}");
    assert_eq!(res_dotdot["code"], "bad_input", "dotdot code: {res_dotdot}");
    passed += 1;

    // 7. Directory inside appeals/ (not a regular file)
    let res_dir = rt.block_on(bot::appeal_open_file(
        handle.clone(),
        sub_dir.to_string_lossy().into_owned(),
    ));
    assert_eq!(res_dir["ok"], false, "directory target must fail: {res_dir}");
    assert_eq!(res_dir["code"], "bad_input", "directory target code: {res_dir}");
    passed += 1;

    // 8. Symlinks pointing outside appeals/ (file link, dir link, broken link)
    #[cfg(unix)]
    {
        let file_link = sub_dir.join("link-secret.noapp_test");
        std::os::unix::fs::symlink(&outside_secret, &file_link).unwrap();
        let res_file_link = rt.block_on(bot::appeal_open_file(
            handle.clone(),
            file_link.to_string_lossy().into_owned(),
        ));
        assert_eq!(res_file_link["ok"], false, "file symlink must fail: {res_file_link}");
        assert_eq!(res_file_link["code"], "bad_input", "file symlink code: {res_file_link}");
        passed += 1;

        let dir_link = sub_dir.join("link-dir");
        std::os::unix::fs::symlink(&evil_prefix_dir, &dir_link).unwrap();
        let res_dir_link = rt.block_on(bot::appeal_open_file(
            handle.clone(),
            dir_link.join("leak.noapp_test").to_string_lossy().into_owned(),
        ));
        assert_eq!(res_dir_link["ok"], false, "dir symlink must fail: {res_dir_link}");
        assert_eq!(res_dir_link["code"], "bad_input", "dir symlink code: {res_dir_link}");
        passed += 1;

        let broken_link = sub_dir.join("broken.noapp_test");
        std::os::unix::fs::symlink(base.join("does-not-exist.noapp_test"), &broken_link).unwrap();
        let res_broken = rt.block_on(bot::appeal_open_file(
            handle.clone(),
            broken_link.to_string_lossy().into_owned(),
        ));
        assert_eq!(res_broken["ok"], false, "broken symlink must fail: {res_broken}");
        assert_eq!(res_broken["code"], "not_found", "broken symlink code: {res_broken}");
        passed += 1;
    }

    // 11. Disallowed extensions inside appeals/ (AP27)
    for bad_name in ["script.sh", "notes.txt", "noext"] {
        let bad_inside = sub_dir.join(bad_name);
        std::fs::write(&bad_inside, b"not media").unwrap();
        let res_ext = rt.block_on(bot::appeal_open_file(
            handle.clone(),
            bad_inside.to_string_lossy().into_owned(),
        ));
        assert_eq!(res_ext["ok"], false, "must reject disallowed extension {bad_name}");
        assert_eq!(res_ext["code"], "bad_input", "must return bad_input for {bad_name}");
        passed += 1;
    }

    let _ = std::fs::remove_dir_all(&base);
    println!("test_appeal_open_file: PASS ({passed} containment assertions verified on main thread)");
}
