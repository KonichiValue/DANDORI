//! The bundled engine is selected at build time. No web content can set a path,
//! supply an argument, launch a helper, or request a native IPC capability.
#[cfg(target_os = "macos")]
#[path = "updates.rs"]
mod updates;
use std::{
    env,
    io::{BufRead, BufReader, Read},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::mpsc,
    thread,
    time::Duration,
};
use tauri::{
    menu::{Menu, MenuItem, Submenu},
    webview::NewWindowResponse,
    Manager, Url, WebviewUrl, WebviewWindowBuilder,
};

pub fn worker() -> Option<PathBuf> {
    let exe = env::current_exe().ok()?;
    let dir = exe.parent()?;
    let path = if cfg!(target_os = "macos") {
        dir.parent()?
            .join("Helpers/DANDORI Engine.app/Contents/MacOS/DANDORI")
    } else {
        dir.join("engine/DANDORI.exe")
    };
    Some(path)
}
fn endpoint(line: &str, fixture: bool) -> Option<(u16, String)> {
    let mut words = line.split_ascii_whitespace();
    if words.next()? != "DANDORI/1" {
        return None;
    }
    let mode = words.next()?;
    if !(if fixture {
        mode == "fixture"
    } else {
        matches!(mode, "owner" | "existing" | "managed")
    }) {
        return None;
    }
    let port = words.next()?.parse::<u16>().ok()?;
    if port < 1024 || words.next().is_some() {
        return None;
    }
    Some((port, mode.into()))
}
fn start(path: &Path, fixture: bool) -> Option<(u16, Child, String)> {
    if !path.is_file() || path.is_symlink() {
        return None;
    }
    let mut cmd = Command::new(path);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000);
    }
    let mut child = cmd
        .arg(if fixture {
            "--native-fixture"
        } else {
            "--native-service"
        })
        .env_remove("DANDORI_CLIENT")
        .env_remove("DANDORI_PORT")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let stream = child.stdout.take()?;
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let mut line = String::new();
        let result = BufReader::new(stream.take(96))
            .read_line(&mut line)
            .ok()
            .filter(|_| line.ends_with('\n'))
            .and_then(|_| endpoint(&line, fixture));
        let _ = tx.send(result);
    });
    let ready = rx.recv_timeout(Duration::from_secs(20)).ok().flatten();
    if let Some((port, mode)) = ready {
        return Some((port, child, mode));
    }
    // Never kill a worker that might be committing a sync.
    drop(child.stdin.take());
    thread::spawn(move || {
        let _ = child.wait();
    });
    None
}
fn same_service(url: &Url, port: u16) -> bool {
    url.scheme() == "http"
        && url.host_str() == Some("127.0.0.1")
        && url.port() == Some(port)
        && url.username().is_empty()
        && url.password().is_none()
}
fn permitted(url: &Url, port: u16) -> bool {
    same_service(url, port)
        && matches!(
            url.path(),
            "/" | "/index.html" | "/workspace" | "/desk" | "/setup"
        )
}
fn browser_link(url: &Url) -> bool {
    url.scheme() == "https"
        && url.host_str().is_some()
        && url.username().is_empty()
        && url.password().is_none()
}
fn document(url: &Url, port: u16) -> bool {
    same_service(url, port)
        && url.query().is_none()
        && url.path().starts_with("/doc/")
        && url.path().len() > 5
}
fn external(url: &Url, port: u16) {
    #[cfg(any(target_os = "macos", target_os = "windows"))]
    if browser_link(url) || document(url, port) {
        let _ = open::that_detached(url.as_str());
    }
}

#[cfg(target_os = "macos")]
fn owner_lock() -> Option<std::fs::File> {
    // Same fixed location as packaging/desktop.py. Only an existing standalone
    // worker uses this barrier. The discovery helper exits before the owner.
    let home = PathBuf::from(env::var_os("HOME")?);
    let path = home.join("Library/Application Support/DANDORI/desktop.lock");
    if !home.is_absolute() || path.is_symlink() {
        return None;
    }
    std::fs::File::open(path).ok()
}

pub fn run(path: &Path, fixture: bool) -> Result<(), &'static str> {
    let ready = start(path, fixture);
    #[cfg(target_os = "macos")]
    let barrier = ready.as_ref().filter(|r| r.2 == "existing").and_then(|_| owner_lock());
    #[cfg(target_os = "macos")]
    let attached = ready.as_ref().is_some_and(|r| {
        r.2 == "managed" || (r.2 == "existing" && barrier.is_none())
    });
    let port = ready.as_ref().map(|r| r.0);
    let mut context = tauri::generate_context!();
    context.config_mut().app.windows.clear();
    context.config_mut().app.with_global_tauri = false;
    let app = tauri::Builder::default()
        .menu(move |handle| {
            let menu = Menu::default(handle)?;
            if port.is_some() {
                let actions = Submenu::with_items(handle, "Workspace", true, &[
                    &MenuItem::with_id(handle, "workspace-today", "Today", true, Some("CmdOrCtrl+1"))?,
                    &MenuItem::with_id(handle, "workspace-meeting", "Meeting scripts", true, Some("CmdOrCtrl+2"))?,
                    &MenuItem::with_id(handle, "workspace-milestones", "Milestones", true, Some("CmdOrCtrl+3"))?,
                    &MenuItem::with_id(handle, "workspace-week", "Week", true, Some("CmdOrCtrl+4"))?,
                    &MenuItem::with_id(handle, "workspace-find", "Find work…", true, Some("CmdOrCtrl+K"))?,
                    &MenuItem::with_id(handle, "workspace-sync", "Sync status", true, Some("CmdOrCtrl+Shift+U"))?,
                    &MenuItem::with_id(handle, "workspace-settings", "Settings…", true, Some("CmdOrCtrl+,"))?,
                ])?;
                menu.insert(&actions, if cfg!(target_os="macos") {3} else {2})?;
            }
            Ok(menu)
        })
        .on_menu_event(move |app,event| {
            // Fixed user actions only. Never interpolate URLs, user text or event payloads.
            let Some(view) = app.get_webview_window("desk") else {return};
            let Some(p) = port else {return};
            if !view.url().is_ok_and(|url| permitted(&url,p)) {return;}
            let script = match event.id().as_ref() {
                "workspace-today" => "if (!document.querySelector('dialog[open]')) {const b=document.getElementById('workMode'); if(b)b.click();else document.querySelector('a[href=\"/workspace\"]')?.click()}",
                "workspace-meeting" => "if (!document.querySelector('dialog[open]')) document.querySelector('#meetingMode:not([hidden])')?.click()",
                "workspace-milestones" => "if (!document.querySelector('dialog[open]')) document.querySelector('#milestoneMode:not([hidden])')?.click()",
                "workspace-week" => "if (!document.querySelector('dialog[open]')) document.querySelector('#weekMode:not([hidden])')?.click()",
                "workspace-find" => "if (!document.querySelector('dialog[open]')) {const search=document.getElementById('search'); if(search){search.focus();search.select()}else{document.querySelector('[data-find]')?.click()}}",
                "workspace-settings" => "if (!document.querySelector('dialog[open]')) document.querySelector('button#settings,button[data-settings]')?.click()",
                "workspace-sync" => "if (!document.querySelector('dialog[open]')) document.querySelector('#sync-btn,#health')?.click()",
                _ => return
            };
            let _ = view.eval(script);
        })
        .setup(move |app| {
            #[cfg(target_os="macos")]
            let updater = !fixture && port.is_some() && updates::start(app.handle().clone(),attached);
            let url = match port {
                Some(p) => WebviewUrl::External(format!("http://127.0.0.1:{p}/").parse()?),
                None => WebviewUrl::App("offline.html".into()),
            };
            let mut view = WebviewWindowBuilder::new(app, "desk", url)
                .title(if fixture {
                    "DANDORI · Test workspace"
                } else {
                    "DANDORI"
                })
                .inner_size(1220., 840.)
                .min_inner_size(640., 480.)
                .on_new_window(move |url, _| {
                    if let Some(port) = port {
                        external(&url, port);
                    }
                    NewWindowResponse::Deny
                });
            if let Some(p) = port {
                #[cfg(target_os="macos")]
                let handle = app.handle().clone();
                #[cfg(target_os="macos")]
                if updater {
                    view=view.initialization_script("Object.defineProperty(window,'dandoriUpdater',{value:true})");
                }
                view = view.on_navigation(move |url| {
                    #[cfg(target_os="macos")]
                    if updater && same_service(url,p) && url.query().is_none() && url.fragment().is_none()
                        && updates::control(&handle,url.path()) {return false;}
                    if permitted(url, p) {
                        return true;
                    }
                    external(url, p);
                    false
                });
            }
            let _desk = view.build()?;
            #[cfg(target_os = "macos")]
            if let Some(port) = port {
                _desk.with_webview(move |webview| {
                    unsafe extern "C" {
                        fn ddn_enable_confirm(view: *mut std::ffi::c_void, port: u16);
                    }
                    // Tauri supplies the live WKWebView on the main thread.
                    unsafe { ddn_enable_confirm(webview.inner(), port) };
                })?;
            }
            Ok(())
        })
        .build(context)
        .map_err(|_| "Cannot create the DANDORI window")?;
    if let Some((_, mut child, mode)) = ready {
        let owns_service = matches!(mode.as_str(), "owner" | "fixture");
        let handle = app.handle().clone();
        // An attached helper exits after discovery. A standalone worker keeps
        // syncing when the view closes. A fixture exits when its stdin closes.
        thread::spawn(move || {
            let _pipe = child.stdin.take();
            if !matches!(child.wait(), Ok(status) if status.success()) {
                return;
            }
            #[cfg(target_os = "macos")]
            if let Some(lock) = barrier {
                // Block this background thread without polling. The lock is
                // released only after the store and HTTP server have closed.
                if lock.lock().is_ok() {
                    updates::exited(handle);
                }
                return;
            }
            if owns_service {
                #[cfg(target_os = "macos")]
                updates::exited(handle);
                #[cfg(not(target_os = "macos"))]
                handle.exit(0);
            }
        });
    }
    app.run(|_, _event| {
        #[cfg(target_os = "macos")]
        match _event {
            tauri::RunEvent::WindowEvent {
                event: tauri::WindowEvent::CloseRequested { api, .. },
                ..
            } if updates::postponing() => api.prevent_close(),
            tauri::RunEvent::ExitRequested { api, .. } if updates::postponing() => {
                api.prevent_exit()
            }
            _ => {}
        }
    });
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn no_remote_navigation_or_mixed_workspaces() {
        for value in [
            "https://127.0.0.1:8787/",
            "http://127.0.0.1:8788/",
            "http://localhost:8787/",
            "http://127.0.0.1:8787/api/status",
            "http://user@127.0.0.1:8787/",
            "file:///etc/hosts",
        ] {
            assert!(!permitted(&value.parse().unwrap(), 8787))
        }
        assert!(permitted(
            &"http://127.0.0.1:8787/workspace#settings".parse().unwrap(),
            8787
        ));
        assert!(browser_link(&"https://example.org/".parse().unwrap()));
        assert!(!browser_link(&"javascript:alert(1)".parse().unwrap()));
    }
    #[test]
    fn documents_are_local_and_cannot_forward_session_queries() {
        assert!(document(
            &"http://127.0.0.1:8787/doc/a%20b.pdf#page=2"
                .parse()
                .unwrap(),
            8787
        ));
        for value in [
            "http://127.0.0.1:8888/doc/a.pdf",
            "http://127.0.0.1:8787/doc/a?k=secret",
            "http://localhost:8787/doc/a",
            "http://127.0.0.1:8787/doc/../api/status",
        ] {
            assert!(!document(&value.parse().unwrap(), 8787));
        }
    }
    #[test]
    fn strict_readiness_protocol() {
        assert_eq!(endpoint("DANDORI/1 managed 8787", false).unwrap().1, "managed");
        assert_eq!(endpoint("DANDORI/1 existing 8787", false).unwrap().1, "existing");
        for text in [
            "DANDORI/1 managed 0",
            "DANDORI/1 owner 99999",
            "DANDORI/1 fixture 9876",
            "DANDORI/1 owner 8888 extra",
            "https://example.org",
            "DANDORI/1 unknown 8787",
        ] {
            assert!(endpoint(text, false).is_none());
        }
        assert!(endpoint("DANDORI/1 managed 8787", true).is_none());
    }
}
