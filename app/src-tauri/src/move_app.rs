//! macOS: "Move to Applications". A copy of publikclip that runs from the opened disk image or
//! from the Downloads folder runs from a read-only place (the disk image itself, or App
//! Translocation: macOS runs a downloaded app that Finder did not move from a random read-only
//! copy). The updater must replace the app bundle where it is, so there the update failed with
//! "Read-only file system (os error 30)" (found in jobleft, the same updater).
//!
//! - At each start, when publikclip.app is not in /Applications or ~/Applications, the app asks
//!   once: "Move to Applications" or "Not now". Nothing else starts before the answer.
//! - "Move to Applications" copies the app to /Applications (an older publikclip there goes to the
//!   Trash), removes the download's quarantine flag from the copy (the app already passed the
//!   Gatekeeper check; with the flag a copy made by a program runs translocated again), puts the
//!   copy in the Downloads folder (not the one on a disk image) in the Trash, ejects the disk
//!   image, and opens the copy in Applications when this process has ended. The sign-in and the
//!   projects are in the home folder (~/.publik, ~/.publikclip), so they stay.
//! - An update that cannot be installed for this reason says so in plain words and offers the
//!   same move (updates.rs).
//!
//! Off for tests: PUBLIK_UPDATE_SELF_TEST (no window), PUBLIK_NO_MOVE_PROMPT=1, CI.

#![cfg_attr(not(target_os = "macos"), allow(dead_code))]

use std::path::{Path, PathBuf};

pub const APP_NAME: &str = "publikclip";
const NO_PROMPT_ENV: &str = "PUBLIK_NO_MOVE_PROMPT";

/// Where the app bundle is, for the question and the update message.
#[derive(Debug, PartialEq, Eq)]
pub enum Place {
    /// In /Applications or ~/Applications (or a folder in one of them).
    Applications,
    /// On a mounted disk image or another volume under /Volumes.
    DiskImage,
    Downloads,
    /// Any other folder (the path of the folder that holds the app).
    Folder(PathBuf),
}

impl Place {
    /// "the disk image", "the Downloads folder", "the folder /Users/a/Desktop".
    pub fn words(&self) -> String {
        match self {
            Place::Applications => "the Applications folder".into(),
            Place::DiskImage => "the disk image".into(),
            Place::Downloads => "the Downloads folder".into(),
            Place::Folder(p) => format!("the folder {}", p.display()),
        }
    }
}

/// The place of the bundle `original` (its real path, not a translocated one).
pub fn classify(original: &Path, home: &Path) -> Place {
    let parent = original.parent().unwrap_or(Path::new("/"));
    if parent.starts_with("/Applications") || parent.starts_with(home.join("Applications")) {
        Place::Applications
    } else if original.starts_with("/Volumes") {
        Place::DiskImage
    } else if parent.starts_with(home.join("Downloads")) {
        Place::Downloads
    } else {
        Place::Folder(parent.to_path_buf())
    }
}

/// The shell script that runs after this process has ended: it waits for the pid, puts the old
/// copy in the Trash, ejects the disk image, then opens the app in Applications.
/// Arguments: $1 pid, $2 the copy to put in the Trash ("" = none), $3 the Trash path for it,
/// $4 the disk image volume to eject ("" = none), $5 the app in Applications.
pub const RELAUNCH_SCRIPT: &str = r#"while /bin/kill -0 "$1" 2>/dev/null; do /bin/sleep 0.2; done
if [ -n "$2" ] && [ -d "$2" ]; then /bin/mv "$2" "$3" 2>/dev/null; fi
if [ -n "$4" ]; then /usr/bin/hdiutil detach "$4" -quiet 2>/dev/null || { /bin/sleep 2; /usr/bin/hdiutil detach "$4" -force -quiet 2>/dev/null; }; fi
/usr/bin/open "$5""#;

/// The volume of a path under /Volumes ("/Volumes/publikclip" for "/Volumes/publikclip/x.app").
pub fn volume_of(path: &Path) -> Option<PathBuf> {
    let mut parts = path.components();
    let (root, volumes, name) = (parts.next()?, parts.next()?, parts.next()?);
    (matches!(root, std::path::Component::RootDir) && volumes.as_os_str() == "Volumes")
        .then(|| Path::new("/Volumes").join(name.as_os_str()))
}

#[cfg(target_os = "macos")]
pub use mac::*;

#[cfg(not(target_os = "macos"))]
pub fn prompt_at_start(_app: &tauri::AppHandle, then: impl FnOnce() + Send + 'static) {
    then();
}

#[cfg(target_os = "macos")]
mod mac {
    use super::*;
    use std::os::raw::{c_char, c_int, c_long, c_uchar, c_void};
    use std::os::unix::ffi::OsStrExt;
    use tauri::AppHandle;
    use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};

    type CFTypeRef = *const c_void;
    #[link(name = "CoreFoundation", kind = "framework")]
    extern "C" {
        fn CFURLCreateFromFileSystemRepresentation(alloc: CFTypeRef, buf: *const c_uchar, len: c_long, is_dir: c_uchar) -> CFTypeRef;
        fn CFURLGetFileSystemRepresentation(url: CFTypeRef, resolve: c_uchar, buf: *mut c_uchar, max: c_long) -> c_uchar;
        fn CFRelease(cf: CFTypeRef);
    }
    #[link(name = "Security", kind = "framework")]
    extern "C" {
        fn SecTranslocateIsTranslocatedURL(path: CFTypeRef, is_translocated: *mut bool, error: *mut CFTypeRef) -> c_uchar;
        fn SecTranslocateCreateOriginalPathForURL(translocated: CFTypeRef, error: *mut CFTypeRef) -> CFTypeRef;
    }
    extern "C" {
        fn access(path: *const c_char, mode: c_int) -> c_int;
    }

    /// The running publikclip.app (…/publikclip.app/Contents/MacOS/<binary>); None for a dev build.
    pub fn running_bundle() -> Option<PathBuf> {
        let exe = std::env::current_exe().ok()?;
        let bundle = exe.ancestors().nth(3)?;
        bundle.extension().is_some_and(|e| e == "app").then(|| bundle.to_path_buf())
    }

    fn cf_url(path: &Path) -> Option<CFTypeRef> {
        let b = path.as_os_str().as_bytes();
        let url = unsafe { CFURLCreateFromFileSystemRepresentation(std::ptr::null(), b.as_ptr(), b.len() as c_long, 1) };
        (!url.is_null()).then_some(url)
    }

    /// True when macOS runs this bundle translocated (from a random read-only copy).
    pub fn is_translocated(bundle: &Path) -> bool {
        let Some(url) = cf_url(bundle) else { return false };
        let mut yes = false;
        let ok = unsafe { SecTranslocateIsTranslocatedURL(url, &mut yes, std::ptr::null_mut()) };
        unsafe { CFRelease(url) };
        ok != 0 && yes
    }

    /// The real path of the bundle: for a translocated one the copy the person opened.
    pub fn original_path(bundle: &Path) -> PathBuf {
        if !is_translocated(bundle) {
            return bundle.to_path_buf();
        }
        let Some(url) = cf_url(bundle) else { return bundle.to_path_buf() };
        let orig = unsafe { SecTranslocateCreateOriginalPathForURL(url, std::ptr::null_mut()) };
        unsafe { CFRelease(url) };
        if orig.is_null() {
            return bundle.to_path_buf();
        }
        let mut buf = vec![0u8; 4096];
        let ok = unsafe { CFURLGetFileSystemRepresentation(orig, 1, buf.as_mut_ptr(), buf.len() as c_long) };
        unsafe { CFRelease(orig) };
        if ok == 0 {
            return bundle.to_path_buf();
        }
        let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
        PathBuf::from(std::ffi::OsStr::from_bytes(&buf[..end]))
    }

    /// The folder that holds the running bundle cannot be written because it is read-only
    /// (translocated, or a disk image): an update cannot replace the app there.
    pub fn read_only_here() -> bool {
        let Some(bundle) = running_bundle() else { return false };
        if is_translocated(&bundle) {
            return true;
        }
        let Some(dir) = bundle.parent() else { return false };
        let Ok(c) = std::ffi::CString::new(dir.as_os_str().as_bytes()) else { return false };
        const W_OK: c_int = 2;
        const EROFS: i32 = 30;
        let denied = unsafe { access(c.as_ptr(), W_OK) } != 0;
        denied && std::io::Error::last_os_error().raw_os_error() == Some(EROFS)
    }

    /// Where the running app is, as the person sees it.
    pub fn current_place() -> Option<Place> {
        let bundle = running_bundle()?;
        Some(classify(&original_path(&bundle), &crate::dirs_home()))
    }

    /// The question at start. `then` runs on "Not now", when there is no question, or when the
    /// move failed; after a move this process ends and the copy in Applications starts.
    pub fn prompt_at_start(app: &AppHandle, then: impl FnOnce() + Send + 'static) {
        let off = std::env::var(NO_PROMPT_ENV).is_ok_and(|v| !v.is_empty() && v != "0") || std::env::var_os("CI").is_some();
        let place = if off { None } else { current_place() };
        let Some(place) = place.filter(|p| *p != Place::Applications) else {
            then();
            return;
        };
        let cannot_update = if read_only_here() { format!(" From there {APP_NAME} cannot update itself.") } else { String::new() };
        let message = format!(
            "{APP_NAME} runs from {}, not from the Applications folder.{cannot_update}\n\n\
             Move {APP_NAME} to Applications? It then opens again from there. Your sign-in and your projects stay.",
            place.words()
        );
        let handle = app.clone();
        app.dialog()
            .message(message)
            .title(format!("Move {APP_NAME} to Applications?"))
            .kind(MessageDialogKind::Info)
            .buttons(MessageDialogButtons::OkCancelCustom("Move to Applications".into(), "Not now".into()))
            .show(move |yes| {
                if yes && move_and_relaunch(&handle) {
                    return;
                }
                then();
            });
    }

    /// Copies the app to Applications and starts the copy after this process. Returns false (and
    /// tells the person) when the move failed; the app then goes on from where it is.
    pub fn move_and_relaunch(app: &AppHandle) -> bool {
        match move_to_applications() {
            Ok((target, trash, volume)) => {
                eprintln!("publikclip move: copied to {}", target.display());
                let (old, old_dest) = trash.unwrap_or_default();
                let spawned = std::process::Command::new("/bin/sh")
                    .arg("-c")
                    .arg(RELAUNCH_SCRIPT)
                    .arg("publikclip-move")
                    .arg(std::process::id().to_string())
                    .arg(&old)
                    .arg(&old_dest)
                    .arg(volume.unwrap_or_default())
                    .arg(&target)
                    .spawn();
                if let Err(e) = spawned {
                    tell(app, &format!("{APP_NAME} is now in the Applications folder, but it could not open it ({e}). Open {APP_NAME} from Applications."));
                }
                // Release the one-window lock first, so the copy does not hand over to this process.
                tauri_plugin_single_instance::destroy(app);
                app.exit(0);
                true
            }
            Err(e) => {
                eprintln!("publikclip move: {e}");
                tell(
                    app,
                    &format!("{APP_NAME} could not move itself to Applications.\n\n{e}\n\nIn Finder, drag {APP_NAME} to the Applications folder, then open it from there."),
                );
                false
            }
        }
    }

    type Moved = (PathBuf, Option<(PathBuf, PathBuf)>, Option<PathBuf>);

    /// The copy. Returns the app in Applications, the old copy to put in the Trash (and where),
    /// and the disk image to eject.
    fn move_to_applications() -> Result<Moved, String> {
        let bundle = running_bundle().ok_or("this is not a packaged app")?;
        let original = original_path(&bundle);
        let name = original.file_name().ok_or("no app name")?.to_owned();
        let target = Path::new("/Applications").join(&name);
        let home = crate::dirs_home();
        let stamp = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0);
        let trash_name = |p: &Path| home.join(".Trash").join(format!("{} {stamp}.app", p.file_stem().unwrap_or_default().to_string_lossy()));
        if target != original {
            if target.exists() {
                std::fs::rename(&target, trash_name(&target)).map_err(|e| format!("The old {APP_NAME} in Applications could not go to the Trash: {e}"))?;
            }
            // From the running bundle: for a translocated app that is a read-only view of the original.
            let out = std::process::Command::new("/usr/bin/ditto").arg(&bundle).arg(&target).output().map_err(|e| e.to_string())?;
            if !out.status.success() {
                let _ = std::fs::remove_dir_all(&target);
                return Err(format!("The copy to Applications failed: {}", String::from_utf8_lossy(&out.stderr).trim()));
            }
        }
        // Without this flag the copy does not run translocated (the app passed Gatekeeper already).
        let _ = std::process::Command::new("/usr/bin/xattr").args(["-dr", "com.apple.quarantine"]).arg(&target).output();
        if !target.join("Contents").join("Info.plist").is_file() {
            return Err("The copy in Applications is not complete.".into());
        }
        let volume = volume_of(&original);
        // The copy the person opened goes to the Trash, unless it is on the disk image (read-only)
        // or it is the app in Applications itself.
        let trash = (volume.is_none() && target != original).then(|| (original.clone(), trash_name(&original)));
        Ok((target, trash, volume))
    }

    fn tell(app: &AppHandle, message: &str) {
        app.dialog().message(message).title(format!("Move {APP_NAME} to Applications")).kind(MessageDialogKind::Warning).show(|_| {});
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn places() {
        let home = Path::new("/Users/a");
        assert_eq!(classify(Path::new("/Applications/publikclip.app"), home), Place::Applications);
        assert_eq!(classify(Path::new("/Applications/Tools/publikclip.app"), home), Place::Applications);
        assert_eq!(classify(Path::new("/Users/a/Applications/publikclip.app"), home), Place::Applications);
        assert_eq!(classify(Path::new("/Volumes/publikclip/publikclip.app"), home), Place::DiskImage);
        assert_eq!(classify(Path::new("/Users/a/Downloads/publikclip.app"), home), Place::Downloads);
        assert_eq!(classify(Path::new("/Users/a/Downloads/x/publikclip.app"), home), Place::Downloads);
        assert_eq!(classify(Path::new("/Users/a/Desktop/publikclip.app"), home), Place::Folder("/Users/a/Desktop".into()));
        assert_eq!(Place::DiskImage.words(), "the disk image");
        assert_eq!(Place::Downloads.words(), "the Downloads folder");
    }

    #[test]
    fn volumes() {
        assert_eq!(volume_of(Path::new("/Volumes/publikclip/publikclip.app")), Some(PathBuf::from("/Volumes/publikclip")));
        assert_eq!(volume_of(Path::new("/Applications/publikclip.app")), None);
        assert_eq!(volume_of(Path::new("/Users/a/Downloads/publikclip.app")), None);
    }

    /// The relaunch script is valid shell (it runs with absolute paths, so the cloud check on a
    /// clean Mac is the test of what it does).
    #[cfg(unix)]
    #[test]
    fn relaunch_script_is_valid_shell() {
        let out = std::process::Command::new("/bin/sh").args(["-n", "-c", RELAUNCH_SCRIPT]).output().unwrap();
        assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
    }
}
