//! Native loopback host. Only the Rust process accepts HTTP connections.
//! Dynamic desktop commands travel over inherited, length-prefixed pipes.
//! The host never forwards raw HTTP, cookies or arbitrary request headers.
use http_body_util::{BodyExt, Full, Limited};
use hyper::{
    body::{Bytes, Incoming},
    header::{self, HeaderValue},
    server::conn::http1,
    service::service_fn,
    Method, Request, Response, StatusCode,
};
use hyper_util::rt::{TokioIo, TokioTimer};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    convert::Infallible,
    io::{self, Read, Write},
    net::Ipv4Addr,
    sync::{
        atomic::{AtomicU64, Ordering},
        mpsc, Arc, Mutex,
    },
    thread,
    time::Duration,
};
use subtle::ConstantTimeEq;
use tokio::{
    net::TcpListener,
    sync::{oneshot, watch, Semaphore},
    time::timeout,
};

type Reply = Response<Full<Bytes>>;
const DEFAULT_CSP: &str =
    "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; connect-src 'self'";
const WORKSPACE_CSP:&str="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'none'; object-src 'none'";
const MAX_PRIVATE: usize = 128 * 1024 * 1024;
const MAX_META: usize = 65536;
const MAX_COMMAND: usize = 256 * 1024;
const MAX_MEDIA: usize = 25 * 1024 * 1024;
const CLIENT: &str = "127.0.0.1";

#[derive(Deserialize)]
struct Config {
    port: u16,
    key: String,
    identity: String,
    version: String,
    version_name: String,
}
struct Frame {
    meta: Value,
    data: Bytes,
}

fn read_frame(source: &mut impl Read) -> io::Result<Frame> {
    let mut sizes = [0; 8];
    source.read_exact(&mut sizes)?;
    let meta = u32::from_be_bytes(sizes[..4].try_into().unwrap()) as usize;
    let data = u32::from_be_bytes(sizes[4..].try_into().unwrap()) as usize;
    if meta == 0 || meta > MAX_META || data > MAX_PRIVATE {
        return Err(io::ErrorKind::InvalidData.into());
    }
    let mut fields = vec![0; meta];
    source.read_exact(&mut fields)?;
    let mut blob = vec![0; data];
    source.read_exact(&mut blob)?;
    Ok(Frame {
        meta: serde_json::from_slice(&fields)?,
        data: Bytes::from(blob),
    })
}
fn write_frame(dest: &mut impl Write, frame: &Frame) -> io::Result<()> {
    let fields = serde_json::to_vec(&frame.meta)?;
    if fields.len() > MAX_META || frame.data.len() > MAX_MEDIA {
        return Err(io::ErrorKind::InvalidData.into());
    }
    dest.write_all(&(fields.len() as u32).to_be_bytes())?;
    dest.write_all(&(frame.data.len() as u32).to_be_bytes())?;
    dest.write_all(&fields)?;
    dest.write_all(&frame.data)?;
    dest.flush()
}

struct App {
    port: u16,
    config: Config,
    workspace: Bytes,
    writes: mpsc::SyncSender<Frame>,
    pending: Mutex<HashMap<u64, oneshot::Sender<Frame>>>,
    serial: AtomicU64,
    commands: Semaphore,
    waits: Semaphore,
    media: Semaphore,
}
struct Pending<'a>(&'a App, u64);
impl Drop for Pending<'_> {
    fn drop(&mut self) {
        if let Ok(mut map) = self.0.pending.lock() {
            map.remove(&self.1);
        }
    }
}
fn bridge(app: Arc<App>, queue: mpsc::Receiver<Frame>, stop: watch::Sender<bool>) {
    let fail = stop.clone();
    thread::spawn(move || {
        let mut out = io::stdout().lock();
        while let Ok(next) = queue.recv() {
            if write_frame(&mut out, &next).is_err() {
                break;
            }
        }
        let _ = fail.send(true);
    });
    thread::spawn(move || {
        let mut input = io::stdin().lock();
        while let Ok(reply) = read_frame(&mut input) {
            let Some(id) = reply.meta["id"].as_u64() else {
                break;
            };
            let Ok(mut pending) = app.pending.lock() else {
                break;
            };
            if let Some(tx) = pending.remove(&id) {
                let _ = tx.send(reply);
            }
        }
        let _ = stop.send(true);
    });
}

fn response(status: StatusCode, body: impl Into<Bytes>, kind: &str) -> Reply {
    let mut output = Response::new(Full::new(body.into()));
    *output.status_mut() = status;
    let h = output.headers_mut();
    h.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_str(kind).unwrap_or(HeaderValue::from_static("application/octet-stream")),
    );
    for (name, value) in [
        ("cache-control", "no-store"),
        ("x-content-type-options", "nosniff"),
        ("x-frame-options", "DENY"),
        ("referrer-policy", "no-referrer"),
        ("cross-origin-resource-policy", "same-origin"),
        ("content-security-policy", DEFAULT_CSP),
        ("x-dandori-host", "rust"),
        ("x-dandori-build", env!("CARGO_PKG_VERSION")),
    ] {
        h.insert(name, HeaderValue::from_static(value));
    }
    output
}
fn error(status: StatusCode, reason: &str) -> Reply {
    let mut out = response(
        status,
        json!({"error":reason}).to_string(),
        "application/json",
    );
    out.headers_mut()
        .insert(header::CONNECTION, HeaderValue::from_static("close"));
    out
}
fn unavailable() -> Reply {
    error(
        StatusCode::SERVICE_UNAVAILABLE,
        "Could not confirm the result. Check the latest board before trying again.",
    )
}
fn finish(frame: Frame) -> Reply {
    let Some(status) = frame.meta["code"]
        .as_u64()
        .and_then(|n| u16::try_from(n).ok())
        .and_then(|c| StatusCode::from_u16(c).ok())
    else {
        return unavailable();
    };
    let Some(headers) = frame.meta["headers"].as_object() else {
        return unavailable();
    };
    let mut reply = response(status, frame.data, "application/octet-stream");
    for (name, value) in headers {
        let name = match name.as_str() {
            "content-type" => "content-type",
            "content-security-policy" => "content-security-policy",
            "content-encoding" => "content-encoding",
            "vary" => "vary",
            "location" if matches!(value.as_str(), Some("/workspace" | "/setup")) => "location",
            "connection" if value == "close" => "connection",
            _ => continue,
        };
        let Some(value) = value.as_str().and_then(|v| HeaderValue::from_str(v).ok()) else {
            return unavailable();
        };
        reply.headers_mut().insert(name, value);
    }
    reply
}

fn valid_key(key: &str, query: Option<&str>, expected: &str, header_present: bool) -> bool {
    if header_present {
        return bool::from(key.as_bytes().ct_eq(expected.as_bytes()));
    }
    let mut fields =
        url::form_urlencoded::parse(query.unwrap_or("").as_bytes()).filter(|p| p.0 == "k");
    fields
        .next()
        .is_some_and(|p| bool::from(p.1.as_bytes().ct_eq(expected.as_bytes())))
        && fields.next().is_none()
}

struct Access {
    length: usize,
    authenticated: bool,
    gzip: bool,
}
fn policy<B>(
    req: &Request<B>,
    port: u16,
    secret: &str,
) -> Result<Access, (StatusCode, &'static str)> {
    let bad = (StatusCode::BAD_REQUEST, "Invalid local request.");
    let denied = (StatusCode::FORBIDDEN, "Open the local app directly.");
    let uri = req.uri();
    if uri.scheme().is_some()
        || uri.authority().is_some()
        || uri.path().starts_with("//")
        || !uri.path().starts_with('/')
        || uri.to_string().len() > 16384
    {
        return Err(bad);
    }
    let post = req.method() == Method::POST;
    if !post && req.method() != Method::GET {
        return Err((StatusCode::METHOD_NOT_ALLOWED, "Unsupported method."));
    }
    let headers = req.headers();
    for field in [
        "host",
        "origin",
        "referer",
        "sec-fetch-site",
        "x-desk-key",
        "content-length",
    ] {
        if headers.get_all(field).iter().count() > 1 {
            return Err(bad);
        }
    }
    let get = |name: &str| {
        headers
            .get(name)
            .map(|v| v.to_str().map(str::trim).map_err(|_| bad))
            .unwrap_or(Ok(""))
    };
    let host = get("host")?.to_ascii_lowercase();
    if ![CLIENT, "localhost", "[::1]"]
        .iter()
        .any(|name| host == format!("{name}:{port}"))
    {
        return Err((
            StatusCode::MISDIRECTED_REQUEST,
            "Wrong application address.",
        ));
    }
    let origin = get("origin")?.to_ascii_lowercase();
    let referer = get("referer")?;
    let own = format!("http://{host}");
    if (!origin.is_empty() && origin != own)
        || !matches!(
            get("sec-fetch-site")?.to_ascii_lowercase().as_str(),
            "" | "none" | "same-origin"
        )
        || (!referer.is_empty() && !referer.to_ascii_lowercase().starts_with(&(own + "/")))
    {
        return Err(denied);
    }
    if headers.contains_key("transfer-encoding")
        || headers.contains_key("content-encoding")
        || headers.contains_key("upgrade")
    {
        return Err(bad);
    }
    let key = get("x-desk-key")?;
    let authenticated = valid_key(key, uri.query(), secret, headers.contains_key("x-desk-key"));
    if post
        && (!authenticated
            || (key.is_empty()
                && matches!(
                    uri.path(),
                    "/api/workspace"
                        | "/api/updates"
                        | "/api/workspace/watch"
                        | "/api/desk/watch"
                        | "/api/desktop/quit"
                )))
    {
        return Err(denied);
    }
    let length = if headers.contains_key("content-length") {
        let value = get("content-length")?;
        if value.len() > 16 || !value.bytes().all(|b| b.is_ascii_digit()) {
            return Err(bad);
        }
        value.parse().map_err(|_| bad)?
    } else {
        0
    };
    if !post && length != 0 {
        return Err(bad);
    }
    let limit = match uri.path() {
        "/api/ask" | "/api/open-ai" | "/api/open-cursor" | "/api/quick-edit" => MAX_MEDIA,
        _ => MAX_COMMAND,
    };
    if length > limit {
        return Err((StatusCode::PAYLOAD_TOO_LARGE, "Request too large."));
    }
    let gzip = get("accept-encoding")?
        .split(',')
        .any(|part| part.trim() == "gzip");
    Ok(Access {
        length,
        authenticated,
        gzip,
    })
}

fn assets(app: &App, path: &str) -> Option<Reply> {
    let css = "text/css; charset=utf-8";
    let js = "text/javascript; charset=utf-8";
    let (kind, data): (&str, &'static [u8]) = match path {
        "/" | "/index.html" => {
            let mut out = response(StatusCode::FOUND, Bytes::new(), "text/plain");
            out.headers_mut()
                .insert(header::LOCATION, HeaderValue::from_static("/workspace"));
            return Some(out);
        }
        "/health" => return Some(response(
            StatusCode::OK,
            json!({"ok":true,"version":app.config.version,"version_name":app.config.version_name})
                .to_string(),
            "application/json",
        )),
        "/workspace" => {
            let mut out = response(
                StatusCode::OK,
                app.workspace.clone(),
                "text/html; charset=utf-8",
            );
            out.headers_mut().insert(
                header::CONTENT_SECURITY_POLICY,
                HeaderValue::from_static(WORKSPACE_CSP),
            );
            return Some(out);
        }
        "/workspace.js" => (js, include_bytes!("../../../core/static/workspace.js")),
        "/ticket.js" => (js, include_bytes!("../../../core/static/ticket.js")),
        "/workspace.css" => (css, include_bytes!("../../../core/static/workspace.css")),
        "/ticket.css" => (css, include_bytes!("../../../core/static/ticket.css")),
        "/workspace-themes.css" => (
            css,
            include_bytes!("../../../core/static/workspace-themes.css"),
        ),
        "/icon-192.png" | "/favicon.ico" => (
            "image/png",
            include_bytes!("../../../packaging/icon-192.png"),
        ),
        "/icon-512.png" => (
            "image/png",
            include_bytes!("../../../packaging/icon-512.png"),
        ),
        _ => {
            let raw = match path {
                "/workspace-art/kraken.css" => include_str!("../../../core/static/kraken.css"),
                "/workspace-art/ukiyoe.css" => include_str!("../../../core/static/ukiyoe.css"),
                "/workspace-art/sakura.css" => include_str!("../../../core/static/sakura.css"),
                "/workspace-art/christmas.css" => {
                    include_str!("../../../core/static/christmas.css")
                }
                _ => return None,
            };
            let start = raw.find(":root{")?;
            let len = raw[start..].find('}')? + 1;
            (css, &raw.as_bytes()[start..start + len])
        }
    };
    Some(response(StatusCode::OK, Bytes::from_static(data), kind))
}

async fn route(app: Arc<App>, req: Request<Incoming>) -> Reply {
    let access = match policy(&req, app.port, &app.config.key) {
        Ok(a) => a,
        Err((status, message)) => return error(status, message),
    };
    let uri = req.uri().clone();
    let path = uri.path();
    let method = req.method().clone();
    let header_key = req.headers().contains_key("x-desk-key");
    if method == Method::GET {
        if let Some(out) = assets(&app, path) {
            return out;
        }
    }
    let wait = matches!(path, "/api/workspace/watch" | "/api/desk/watch");
    let pool = if wait { &app.waits } else { &app.commands };
    let busy = || {
        error(
            StatusCode::TOO_MANY_REQUESTS,
            "The desktop service is busy. Check again shortly.",
        )
    };
    let Ok(_active) = pool.try_acquire() else {
        return busy();
    };
    let _media = if access.length > MAX_COMMAND {
        match app.media.try_acquire() {
            Ok(p) => Some(p),
            Err(_) => return busy(),
        }
    } else {
        None
    };
    let bytes = match timeout(
        Duration::from_secs(20),
        Limited::new(req.into_body(), access.length).collect(),
    )
    .await
    {
        Ok(Ok(collected)) => collected.to_bytes(),
        _ => return error(StatusCode::BAD_REQUEST, "Could not read request."),
    };
    if bytes.len() != access.length {
        return error(StatusCode::BAD_REQUEST, "Incomplete request.");
    }
    let id = app.serial.fetch_add(1, Ordering::Relaxed);
    let (sender, rx) = oneshot::channel();
    let meta = json!({"id":id,"path":uri.to_string(),"method":method.as_str(),"authorized":access.authenticated,"header_key":header_key,"gzip":access.gzip});
    let _pending = Pending(&app, id);
    if let Ok(mut pending) = app.pending.lock() {
        pending.insert(id, sender);
    } else {
        return unavailable();
    }
    if app.writes.try_send(Frame { meta, data: bytes }).is_err() {
        return busy();
    }
    let deadline = if wait { 25 } else { 120 };
    match timeout(Duration::from_secs(deadline), rx).await {
        Ok(Ok(result)) => finish(result),
        _ => unavailable(),
    }
}

async fn serve(config: Config) -> io::Result<()> {
    if config.key.len() < 16
        || !config
            .key
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_'))
        || config.identity.len() != 48
        || !config.identity.bytes().all(|b| b.is_ascii_hexdigit())
        || (config.port != 0 && config.port < 1024)
    {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    let tcp = TcpListener::bind((Ipv4Addr::LOCALHOST, config.port)).await?;
    let port = tcp.local_addr()?.port();
    let workspace = include_str!("../../../core/static/workspace.html")
        .replace("__WORKSPACE_ID__", &config.identity)
        .replace("__DESK_KEY__", &config.key);
    let (writes, queue) = mpsc::sync_channel(28);
    let (stop, mut quit) = watch::channel(false);
    let app = Arc::new(App {
        port,
        config,
        workspace: Bytes::from(workspace),
        writes,
        pending: Mutex::new(HashMap::new()),
        serial: AtomicU64::new(1),
        commands: Semaphore::new(16),
        waits: Semaphore::new(12),
        media: Semaphore::new(2),
    });
    write_frame(
        &mut io::stdout().lock(),
        &Frame {
            meta: json!({"port":port,"protocol":1}),
            data: Bytes::new(),
        },
    )?;
    bridge(app.clone(), queue, stop);
    let sockets = Arc::new(Semaphore::new(64));
    let mut connections = tokio::task::JoinSet::new();
    loop {
        tokio::select! {
            _=quit.changed()=>break,
            Some(_)=connections.join_next()=>{},
            incoming=tcp.accept()=>{
                let (stream,addr)=incoming?;
                if !addr.ip().is_loopback(){continue}
                let Ok(permit)=sockets.clone().try_acquire_owned() else{continue};
                stream.set_nodelay(true)?;
                let state=app.clone();
                let mut close=quit.clone();
                connections.spawn(async move{
                    let _permit=permit;
                    let service=service_fn(move |request|{
                        let state=state.clone();
                        async move{Ok::<_,Infallible>(route(state,request).await)}
                    });
                    let connection=http1::Builder::new()
                        .timer(TokioTimer::new())
                        .header_read_timeout(Duration::from_secs(15))
                        .max_buf_size(64*1024)
                        .serve_connection(TokioIo::new(stream),service);
                    tokio::pin!(connection);
                    tokio::select!{
                        _=&mut connection=>{},
                        _=close.changed()=>{
                            connection.as_mut().graceful_shutdown();
                            let _=timeout(Duration::from_secs(1),connection).await;
                        }
                    }
                });
            }
        }
    }
    drop(tcp);
    let _ = timeout(Duration::from_millis(1200), async {
        while connections.join_next().await.is_some() {}
    })
    .await;
    Ok(())
}
pub fn run() -> i32 {
    let Ok(frame) = read_frame(&mut io::stdin().lock()) else {
        return 1;
    };
    let Ok(config) = serde_json::from_value(frame.meta) else {
        return 1;
    };
    let Ok(runtime) = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()
    else {
        return 1;
    };
    if runtime.block_on(serve(config)).is_ok() {
        0
    } else {
        1
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn local(path: &str) -> hyper::http::request::Builder {
        Request::post(path)
            .header("host", "127.0.0.1:4989")
            .header("x-desk-key", "local-test")
    }
    #[test]
    fn command_bounds_and_headers() {
        for (name, value) in [
            ("origin", "https://example.org"),
            ("referer", "http://127.0.0.1:49890/"),
            ("host", "localhost:4989"),
            ("sec-fetch-site", "same-site"),
            ("transfer-encoding", "chunked"),
            ("x-desk-key", "other"),
            ("content-length", "-1"),
        ] {
            assert!(policy(
                &local("/api/workspace")
                    .header(name, value)
                    .body(())
                    .unwrap(),
                4989,
                "local-test"
            )
            .is_err())
        }
        for (path, len, ok) in [
            ("/api/workspace", MAX_COMMAND, true),
            ("/api/workspace", MAX_COMMAND + 1, false),
            ("/api/open-ai", MAX_MEDIA, true),
            ("/api/ask", MAX_MEDIA + 1, false),
        ] {
            assert_eq!(
                policy(
                    &local(path).header("content-length", len).body(()).unwrap(),
                    4989,
                    "local-test"
                )
                .is_ok(),
                ok
            )
        }
        assert!(!valid_key("", Some("k=abc&k=abc"), "abc", false));
        assert!(!valid_key("unknown", Some("k=abc"), "abc", true));
    }
    #[test]
    fn framed_messages_respect_boundaries() {
        let mut buf = Vec::new();
        for id in 0..4 {
            write_frame(
                &mut buf,
                &Frame {
                    meta: json!({"id":id}),
                    data: Bytes::from_static(b"\x00\x01\n\xff"),
                },
            )
            .unwrap();
        }
        let mut source = buf.as_slice();
        for id in 0..4 {
            let frame = read_frame(&mut source).unwrap();
            assert_eq!(frame.meta["id"], id);
            assert_eq!(&frame.data[..], b"\x00\x01\n\xff");
        }
        assert!(read_frame(&mut [255u8; 8].as_slice()).is_err());
        assert!(read_frame(&mut &buf[..10]).is_err());
    }
}
