//! "Report a Bug": the call to publik, and the entries on the app's icon (Help menu and Dock menu on a Mac, taskbar
//! menu on Windows; the Help menu on Windows is in updates.rs).
//!
//! The windows draw the button and the page themselves (app/src/report.ts). A report holds only what the page shows:
//! the person's text, the pictures they add, the version, the system, fixed names of pages and error texts. Never the
//! name, the link or the words of a video.
use base64::{engine::general_purpose::STANDARD, Engine};
use reqwest::multipart::{Form, Part};
use std::sync::atomic::{AtomicBool, Ordering::SeqCst};
use std::sync::Mutex;
use std::time::Duration;
use tauri::{AppHandle, Emitter, Manager};

use crate::{publik, publik_gate};

/// The id of the menu items "Report a Bug".
pub const MENU_ID: &str = "publik-report";
/// The Windows taskbar menu starts the app with this argument.
#[cfg_attr(not(windows), allow(dead_code))]
pub const ARGUMENT: &str = "--report-a-bug";

/// The window in front must open the page. It asks when it starts and on every "publik-report-open", so a call that
/// comes before it listens is not lost.
static ASKED: AtomicBool = AtomicBool::new(false);

/// The text that is not sent yet, in memory only: the sign-in window closes after the sign-in.
static DRAFT: Mutex<Draft> = Mutex::new(Draft { text: String::new(), email: String::new() });

#[derive(Clone, serde::Serialize)]
pub struct Draft {
    text: String,
    email: String,
}

/// The page calls it on every change, and with an empty text after the report is sent.
#[tauri::command]
pub fn publik_report_keep(text: String, email: String) {
    *DRAFT.lock().unwrap_or_else(|e| e.into_inner()) = Draft { text, email };
}

#[derive(serde::Deserialize)]
pub struct Report {
    description: String,
    email: String,
    screenshots: Vec<String>,
}

#[tauri::command]
pub async fn publik_report(report: Report) -> serde_json::Value {
    let url = format!("{}/api/report", publik::origin());
    send(&url, publik::read_credential().and_then(|c| c["key"].as_str().map(String::from)), report).await.unwrap_or_else(|_| serde_json::json!({ "ok": false }))
}

/// The publik key of this computer goes with the report, when there is one. A bad key never stops a report.
async fn send(url: &str, key: Option<String>, report: Report) -> Result<serde_json::Value, Box<dyn std::error::Error + Send + Sync>> {
    let mut form = Form::new()
        .text("appSlug", publik::APP_SLUG)
        .text("surface", "in_app")
        .text("platform", std::env::consts::OS)
        .text("appVersion", publik::APP_VERSION)
        .text("description", report.description);
    if !report.email.is_empty() {
        form = form.text("email", report.email);
    }
    for (i, picture) in report.screenshots.iter().take(3).enumerate() {
        let part = Part::bytes(STANDARD.decode(picture)?).file_name(format!("screenshot-{}.jpg", i + 1)).mime_str("image/jpeg")?;
        form = form.part("screenshots", part);
    }
    // This build of reqwest has no TLS provider of its own (Cargo.toml). An error here means that there is one already.
    let _ = rustls::crypto::ring::default_provider().install_default();
    let mut call = reqwest::Client::new().post(url).timeout(Duration::from_secs(60)).multipart(form);
    if let Some(key) = key {
        call = call.bearer_auth(key);
    }
    Ok(call.send().await?.json().await?)
}

#[derive(serde::Serialize)]
pub struct Info {
    version: &'static str,
    /// A Mac's web view hides the version of macOS and the model.
    os: Option<String>,
    draft: Draft,
}

#[tauri::command]
pub async fn publik_report_info() -> Info {
    #[cfg(target_os = "macos")]
    let os = std::process::Command::new("/usr/sbin/sysctl")
        .args(["-n", "kern.osproductversion", "hw.model"])
        .output()
        .ok()
        .map(|o| format!("macOS {}", String::from_utf8_lossy(&o.stdout).trim().replace('\n', ", ")));
    #[cfg(not(target_os = "macos"))]
    let os = None;
    Info { version: publik::APP_VERSION, os, draft: DRAFT.lock().unwrap_or_else(|e| e.into_inner()).clone() }
}

/// Must the window open the page now? True once for each call.
#[tauri::command]
pub fn publik_report_asked() -> bool {
    ASKED.swap(false, SeqCst)
}

/// Opens the page from any menu: in the main window, or in the sign-in window when there is no main window yet. On its
/// own thread, because the app can still be on its way to its first window.
pub fn open(app: &AppHandle) {
    let app = app.clone();
    std::thread::spawn(move || {
        let window = loop {
            match app.get_webview_window(publik_gate::MAIN_LABEL).or_else(|| app.get_webview_window(publik_gate::GATE_LABEL)) {
                Some(window) => break window,
                None => std::thread::sleep(Duration::from_millis(100)),
            }
        };
        ASKED.store(true, SeqCst);
        let _ = (window.unminimize(), window.show(), window.set_focus());
        let _ = app.emit_to(window.label(), "publik-report-open", ());
    });
}

/// The entries on the app's icon. Call it in `setup`, on the main thread, after `updates::install_menu`.
pub fn setup(app: &AppHandle) -> tauri::Result<()> {
    app.on_menu_event(|app, event| {
        if event.id() == MENU_ID {
            open(app)
        }
    });
    #[cfg(target_os = "macos")]
    {
        use tauri::menu::{Menu, MenuItem, Submenu, HELP_SUBMENU_ID};
        let menu = match app.menu() {
            Some(menu) => menu,
            None => Menu::default(app)?,
        };
        let item = MenuItem::with_id(app, MENU_ID, "Report a Bug", true, None::<&str>)?;
        match menu.get(HELP_SUBMENU_ID).and_then(|help| help.as_submenu().cloned()) {
            Some(help) => help.append(&item)?,
            None => menu.append(&Submenu::with_items(app, "Help", true, &[&item])?)?,
        }
        app.set_menu(menu)?;

        static APP: std::sync::OnceLock<AppHandle> = std::sync::OnceLock::new();
        let _ = APP.set(app.clone());
        if !crate::publik_dock::install(|| {
            if let Some(app) = APP.get() {
                open(app)
            }
        }) {
            eprintln!("publikclip: no Dock menu entry for Report a Bug");
        }
    }
    #[cfg(target_os = "windows")]
    {
        // The installer gives this ID to the shortcut. Without it, Windows chose another ID on the first start after the
        // installation, and the taskbar menu had no "Report a Bug". It must be set before the first window.
        let id = windows::core::HSTRING::from(app.config().identifier.as_str());
        let _ = unsafe { windows::Win32::UI::Shell::SetCurrentProcessExplicitAppUserModelID(&id) };
        if std::env::args().any(|a| a == ARGUMENT) {
            open(app);
        }
        // On its own thread: COM is not ready on the main thread yet, and the app starts without a wait.
        std::thread::spawn(|| {
            if let Err(e) = unsafe { taskbar_menu() } {
                eprintln!("publikclip: no taskbar menu entry for Report a Bug: {e}");
            }
        });
    }
    Ok(())
}

/// "Report a Bug" under a right click on the taskbar button. It starts the app with ARGUMENT, and the running app gets
/// that through the single-instance plugin.
#[cfg(target_os = "windows")]
unsafe fn taskbar_menu() -> windows::core::Result<()> {
    use windows::core::{w, Interface, GUID, HSTRING, PROPVARIANT};
    use windows::Win32::System::Com::{CoCreateInstance, CoInitializeEx, CLSCTX_INPROC_SERVER, COINIT_APARTMENTTHREADED};
    use windows::Win32::UI::Shell::Common::{IObjectArray, IObjectCollection};
    use windows::Win32::UI::Shell::PropertiesSystem::{IPropertyStore, PROPERTYKEY};
    use windows::Win32::UI::Shell::{DestinationList, EnumerableObjectCollection, ICustomDestinationList, IShellLinkW, ShellLink};
    const TITLE: PROPERTYKEY = PROPERTYKEY { fmtid: GUID::from_u128(0xf29f85e0_4ff9_1068_ab91_08002b27b3d9), pid: 2 };

    CoInitializeEx(None, COINIT_APARTMENTTHREADED).ok()?; // the thread ends after this, so nothing has to undo it
    let exe = HSTRING::from(std::env::current_exe().unwrap_or_default().as_os_str());
    let link: IShellLinkW = CoCreateInstance(&ShellLink, None, CLSCTX_INPROC_SERVER)?;
    link.SetPath(&exe)?;
    link.SetArguments(&HSTRING::from(ARGUMENT))?;
    link.SetDescription(w!("Report a Bug"))?;
    link.SetIconLocation(&exe, 0)?;
    let title: IPropertyStore = link.cast()?;
    title.SetValue(&TITLE, &PROPVARIANT::from("Report a Bug"))?;
    title.Commit()?;

    let tasks: IObjectCollection = CoCreateInstance(&EnumerableObjectCollection, None, CLSCTX_INPROC_SERVER)?;
    tasks.AddObject(&link)?;
    let list: ICustomDestinationList = CoCreateInstance(&DestinationList, None, CLSCTX_INPROC_SERVER)?;
    let mut slots = 0;
    let _removed: IObjectArray = list.BeginList(&mut slots)?;
    list.AddUserTasks(&tasks)?;
    list.CommitList()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};

    /// Takes one call, gives back `answer`, and returns what arrived.
    fn one_call(answer: &'static str) -> (String, std::thread::JoinHandle<String>) {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}/api/report", listener.local_addr().unwrap());
        let got = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            stream.set_read_timeout(Some(Duration::from_millis(500))).unwrap();
            let (mut all, mut buf) = (Vec::new(), [0u8; 4096]);
            while let Ok(n @ 1..) = stream.read(&mut buf) {
                all.extend_from_slice(&buf[..n]);
            }
            let _ = write!(stream, "HTTP/1.1 200 OK\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{answer}", answer.len());
            String::from_utf8_lossy(&all).into_owned()
        });
        (url, got)
    }

    #[test]
    fn the_unsent_text_stays_for_the_next_window() {
        publik_report_keep("I cannot sign in.".into(), "a@b.co".into());
        let rt = tokio::runtime::Builder::new_current_thread().enable_all().build().unwrap();
        let draft = rt.block_on(publik_report_info()).draft;
        assert_eq!((draft.text.as_str(), draft.email.as_str()), ("I cannot sign in.", "a@b.co"));
    }

    #[test]
    fn a_report_carries_the_fields_the_picture_and_the_key() {
        let rt = tokio::runtime::Builder::new_current_thread().enable_all().build().unwrap();
        let report = || Report { description: "The button does nothing.".into(), email: "a@b.co".into(), screenshots: vec![STANDARD.encode("JPEG")] };
        let (url, got) = one_call(r#"{"ok":true,"statusPath":"/reports/1"}"#);
        let answer = rt.block_on(send(&url, Some("pk_test".into()), report())).unwrap();
        assert_eq!(answer["ok"], true);
        let got = got.join().unwrap();
        assert!(got.starts_with("POST /api/report HTTP/1.1"));
        assert!(got.to_lowercase().contains("authorization: bearer pk_test"));
        for (name, value) in [("appSlug", "publikclip"), ("surface", "in_app"), ("platform", std::env::consts::OS), ("appVersion", publik::APP_VERSION), ("description", "The button does nothing."), ("email", "a@b.co")] {
            assert!(got.contains(&format!("name=\"{name}\"\r\n\r\n{value}\r\n")), "{name}: {got}");
        }
        assert!(got.contains("name=\"screenshots\"; filename=\"screenshot-1.jpg\"\r\nContent-Type: image/jpeg\r\n\r\nJPEG"));
        // Nobody answers: an error, so the page says that the report was not sent.
        assert!(rt.block_on(send("http://127.0.0.1:1/api/report", None, report())).is_err());
    }
}
