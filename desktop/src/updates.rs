//! The WebView has no native IPC permissions. These four navigation signals
//! can only query or operate the system updater configured by the signed app.
use tauri::{AppHandle, Manager};
static HOST: std::sync::OnceLock<AppHandle> = std::sync::OnceLock::new();
unsafe extern "C" {
    fn ddn_start(attached: i32, callback: extern "C" fn(), offer: extern "C" fn()) -> i32;
    fn ddn_control(action: i32) -> i32;
    fn ddn_stopped() -> i32;
}

pub fn start(handle: AppHandle, attached: bool) -> bool {
    // Called during Tauri setup on the main thread.
    if HOST.set(handle).is_err() {
        return false;
    }
    unsafe { ddn_start(i32::from(attached), request_stop, offer_update) == 1 }
}

// Only query AppKit on the main event loop. The owner must have stopped
// before Sparkle can replace its executable, including on Cmd-Q or close.
pub fn postponing() -> bool {
    unsafe { ddn_control(0) & 8 != 0 }
}

fn action(path: &str) -> Option<i32> {
    match path {
        "/_updates/status" => Some(0),
        "/_updates/check" => Some(1),
        "/_updates/enable" => Some(2),
        "/_updates/disable" => Some(3),
        _ => None,
    }
}

pub fn control(handle: &AppHandle, path: &str) -> bool {
    if path == "/_updates/finish-managed" {
        let h = handle.clone();
        let _ = handle.run_on_main_thread(move || {
            // Only a managed window with a verified Sparkle offer can yield.
            if unsafe { ddn_control(0) } & 48 == 48 {
                h.exit(0);
            }
        });
        return true;
    }
    let Some(id) = action(path) else { return false };
    let h = handle.clone();
    let _ = handle.run_on_main_thread(move || {
        let flags = unsafe { ddn_control(id) };
        if let Some(view) = h.get_webview_window("desk") {
            let _ = view.eval(format!(
                "window.dispatchEvent(new CustomEvent('dandori-updates',{{detail:{flags}}}))"
            ));
        }
    });
    true
}

extern "C" fn offer_update() {
    if let Some(handle) = HOST.get() {
        control(handle, "/_updates/status");
    }
}

extern "C" fn request_stop() {
    if let Some(view) = HOST.get().and_then(|h| h.get_webview_window("desk")) {
        let _ = view.eval("window.dispatchEvent(new Event('dandori-update-ready'))");
    }
}

pub fn exited(handle: AppHandle) {
    let h = handle.clone();
    let _ = handle.run_on_main_thread(move || {
        // A successful owner exit is the restart barrier. Normal Quit
        // continues to behave like Quit, with no automatic relaunch.
        if unsafe { ddn_stopped() } == 0 {
            h.exit(0)
        }
    });
}

#[test]
fn only_fixed_actions() {
    assert_eq!(action("/_updates/check"), Some(1));
    for path in [
        "/_updates/install",
        "/_updates/enable/other",
        "/_updates/check?url=other",
    ] {
        assert_eq!(action(path), None);
    }
}
