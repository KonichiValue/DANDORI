//! A single native authorization or refresh per process. The storage worker
//! never receives a grant. Only the host talks to the account's OS vault.
use crate::transport;
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use regex::Regex;
use serde::Deserialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    io::{self, BufRead, Read, Write},
    net::{Ipv4Addr, TcpListener, TcpStream},
    sync::LazyLock,
    time::{Duration, Instant},
};
use subtle::ConstantTimeEq;
use url::form_urlencoded;
use zeroize::Zeroizing;

const CALLBACK: &str = "/oauth/callback";
const WINDOW: Duration = Duration::from_secs(180);
const MAX_BODY: usize = 65536;
const MAX_INPUT: u64 = 262144;
const MAX_HEADER: usize = 32768;
static DISALLOWED: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new("(?i)write|admin|modify|manage|send|delete|edit|create")
        .expect("OAuth scope pattern")
});
static UNPRINTABLE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"[\p{C}\p{Zl}\p{Zp}\x{A0}\x{1680}\x{2000}-\x{200A}\x{202F}\x{205F}\x{3000}]")
        .expect("OAuth printable pattern")
});

#[derive(Debug, PartialEq)]
enum Failure {
    Config,
    Auth,
    Network,
    Timeout,
    Rate(String),
    Host,
}
type Result<T> = std::result::Result<T, Failure>;
impl From<io::Error> for Failure {
    fn from(_: io::Error) -> Self {
        Self::Host
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Profile {
    endpoint: String,
    issuer: String,
    authorization_endpoint: String,
    token_endpoint: String,
    client_id: String,
    scope: String,
}
impl Profile {
    fn validate(&self) -> Result<()> {
        for s in [
            &self.endpoint,
            &self.issuer,
            &self.authorization_endpoint,
            &self.token_endpoint,
        ] {
            transport::endpoint(s).map_err(|_| Failure::Config)?;
        }
        if self.client_id.is_empty()
            || self.client_id.len() > 2048
            || !self.client_id.bytes().all(|b| b.is_ascii_graphic())
            || self.scope.trim().is_empty()
            || self.scope.len() > 2048
            || DISALLOWED.is_match(&self.scope)
            || !self
                .scope
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_:./ -".contains(&b))
        {
            return Err(Failure::Config);
        }
        Ok(())
    }
}

#[derive(Deserialize)]
struct Resource {
    resource: String,
    authorization_servers: Vec<String>,
}
#[derive(Deserialize)]
struct Issuer {
    issuer: String,
    authorization_endpoint: String,
    token_endpoint: String,
    code_challenge_methods_supported: Vec<String>,
    #[serde(default)]
    authorization_response_iss_parameter_supported: bool,
}
#[derive(Deserialize)]
struct Token {
    access_token: String,
    token_type: String,
    expires_in: u64,
    #[serde(default, deserialize_with = "provided_string")]
    refresh_token: Option<String>,
    #[serde(default, deserialize_with = "provided_string")]
    scope: Option<String>,
}

// An omitted refresh_token keeps the previous grant. An explicit null
// is malformed and must not be treated as authorization to reuse it.
fn provided_string<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> std::result::Result<Option<String>, D::Error> {
    String::deserialize(deserializer).map(Some)
}
type Fetch<'a> = dyn FnMut(&str, Option<&str>) -> std::result::Result<transport::Response, transport::Failure>
    + 'a;
fn request(
    fetch: &mut Fetch<'_>,
    url: &str,
    form: Option<&str>,
) -> Result<Option<Zeroizing<Vec<u8>>>> {
    let response = fetch(url, form).map_err(|e| match e {
        transport::Failure::Limit | transport::Failure::Invalid => Failure::Config,
        _ => Failure::Network,
    })?;
    match response.status {
        200 => {}
        404 if form.is_none() => return Ok(None),
        429 | 503 => {
            return Err(Failure::Rate(
                response.retry_after.chars().take(100).collect(),
            ))
        }
        // Keep a valid refresh grant on transient gateway failures.
        408 | 500..=599 => return Err(Failure::Network),
        _ if form.is_some() => return Err(Failure::Auth),
        _ => return Err(Failure::Config),
    }
    if response.media != "application/json" || response.body.len() > MAX_BODY {
        return Err(Failure::Config);
    }
    Ok(Some(Zeroizing::new(response.body)))
}

fn discover<T: serde::de::DeserializeOwned>(
    fetch: &mut Fetch<'_>,
    locations: Vec<String>,
) -> Result<T> {
    let mut tried = Vec::new();
    for path in locations {
        if tried.contains(&path) {
            continue;
        }
        if let Some(data) = request(fetch, &path, None)? {
            return serde_json::from_slice(&data).map_err(|_| Failure::Config);
        }
        tried.push(path)
    }
    Err(Failure::Config)
}

fn origin_suffix(url: &str) -> (&str, &str) {
    let trimmed = url.trim_end_matches('/');
    let start = trimmed[8..].find('/').map_or(trimmed.len(), |i| i + 8);
    trimmed.split_at(start)
}

fn metadata(cfg: &Profile, fetch: &mut Fetch<'_>) -> Result<bool> {
    // Never follow locations supplied by remote discovery documents.
    let (origin, path) = origin_suffix(&cfg.endpoint);
    let base = format!("{origin}/.well-known/oauth-protected-resource");
    let resource: Resource = discover(fetch, vec![format!("{base}{path}"), base])?;
    if resource.resource != cfg.endpoint || !resource.authorization_servers.contains(&cfg.issuer) {
        return Err(Failure::Config);
    }
    let (origin, path) = origin_suffix(&cfg.issuer);
    let auth: Issuer = discover(
        fetch,
        vec![
            format!("{origin}/.well-known/oauth-authorization-server{path}"),
            format!("{origin}/.well-known/openid-configuration{path}"),
            format!("{origin}{path}/.well-known/openid-configuration"),
        ],
    )?;
    if auth.issuer != cfg.issuer
        || auth.authorization_endpoint != cfg.authorization_endpoint
        || auth.token_endpoint != cfg.token_endpoint
        || !auth
            .code_challenge_methods_supported
            .iter()
            .any(|s| s == "S256")
    {
        return Err(Failure::Config);
    }
    Ok(auth.authorization_response_iss_parameter_supported)
}

fn refresh_valid(raw: &str) -> bool {
    !raw.is_empty() && raw.chars().count() <= 16384 && !UNPRINTABLE.is_match(raw)
}

fn exchange(
    cfg: &Profile,
    fetch: &mut Fetch<'_>,
    fields: &[(&str, &str)],
    old: &str,
) -> Result<Value> {
    let body = Zeroizing::new(
        form_urlencoded::Serializer::new(String::new())
            .extend_pairs(fields)
            .append_pair("client_id", &cfg.client_id)
            .append_pair("resource", &cfg.endpoint)
            .finish(),
    );
    let raw = request(fetch, &cfg.token_endpoint, Some(&body))?.ok_or(Failure::Auth)?;
    let token: Token = serde_json::from_slice(&raw).map_err(|_| Failure::Auth)?;
    let refresh = token.refresh_token.as_deref().unwrap_or(old);
    if !token.token_type.eq_ignore_ascii_case("bearer")
        || !(1..=31536000).contains(&token.expires_in)
        || !(1..=16384).contains(&token.access_token.len())
        || !token
            .access_token
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._~+/=-".contains(&b))
        || (!refresh.is_empty() && !refresh_valid(refresh))
    {
        return Err(Failure::Auth);
    }
    if let Some(granted) = token.scope {
        if granted
            .split_whitespace()
            .any(|s| !cfg.scope.split_whitespace().any(|want| want == s))
        {
            return Err(Failure::Auth);
        }
    }
    Ok(json!({"token":token.access_token,"refresh":refresh,"validity":token.expires_in}))
}

struct Grant {
    state: String,
    verifier: Zeroizing<String>,
    redirect: String,
    require_issuer: bool,
}
impl Grant {
    fn new(port: u16, require_issuer: bool) -> Result<Self> {
        let mut entropy = Zeroizing::new([0u8; 80]);
        getrandom::fill(entropy.as_mut()).map_err(|_| Failure::Host)?;
        Ok(Self {
            state: URL_SAFE_NO_PAD.encode(&entropy[..32]),
            verifier: Zeroizing::new(URL_SAFE_NO_PAD.encode(&entropy[32..])),
            redirect: format!("http://127.0.0.1:{port}{CALLBACK}"),
            require_issuer,
        })
    }
    fn link(&self, cfg: &Profile) -> String {
        let proof = URL_SAFE_NO_PAD.encode(Sha256::digest(self.verifier.as_bytes()));
        let params = form_urlencoded::Serializer::new(String::new())
            .append_pair("response_type", "code")
            .append_pair("client_id", &cfg.client_id)
            .append_pair("resource", &cfg.endpoint)
            .append_pair("scope", &cfg.scope)
            .append_pair("redirect_uri", &self.redirect)
            .append_pair("state", &self.state)
            .append_pair("code_challenge_method", "S256")
            .append_pair("code_challenge", &proof)
            .finish();
        format!("{}?{params}", cfg.authorization_endpoint)
    }
    fn code(&self, cfg: &Profile, query: &str) -> Result<Option<String>> {
        if query.split('&').count() > 12 || query.split('&').any(|pair| !pair.contains('=')) {
            return Ok(None);
        }
        let mut fields = HashMap::new();
        for (k, v) in form_urlencoded::parse(query.as_bytes()) {
            if fields.insert(k, v).is_some() {
                return Ok(None);
            }
        }
        let Some(state) = fields.get("state") else {
            return Ok(None);
        };
        if !bool::from(state.as_bytes().ct_eq(self.state.as_bytes())) {
            return Ok(None);
        }
        let code = fields.get("code").ok_or(Failure::Auth)?;
        if fields.contains_key("error")
            || code.is_empty()
            || code.chars().count() > 8192
            || UNPRINTABLE.is_match(code)
            || code.contains('\u{fffd}')
            || ((self.require_issuer || fields.contains_key("iss"))
                && fields.get("iss").map(|s| s.as_ref()) != Some(cfg.issuer.as_str()))
        {
            return Err(Failure::Auth);
        }
        Ok(Some(code.to_string()))
    }
}

fn request_query(socket: &mut TcpStream, port: u16, expires: Instant) -> Option<String> {
    let mut bytes = Zeroizing::new(Vec::new());
    let mut chunk = Zeroizing::new([0; 2048]);
    let end = (Instant::now() + Duration::from_secs(2)).min(expires);
    loop {
        let left = end.checked_duration_since(Instant::now())?;
        socket.set_read_timeout(Some(left)).ok()?;
        let count = socket.read(chunk.as_mut()).ok()?;
        if count == 0 || bytes.len() + count > MAX_HEADER {
            return None;
        }
        bytes.extend_from_slice(&chunk[..count]);
        if bytes.ends_with(b"\r\n\r\n") {
            break;
        }
    }
    let mut headers = [httparse::EMPTY_HEADER; 96];
    let mut req = httparse::Request::new(&mut headers);
    if req.parse(&bytes).ok()? != httparse::Status::Complete(bytes.len())
        || req.method != Some("GET")
    {
        return None;
    }
    let host = format!("127.0.0.1:{port}");
    let mut host_count = 0;
    for h in req.headers.iter() {
        if h.name.eq_ignore_ascii_case("host") {
            if h.value != host.as_bytes() {
                return None;
            }
            host_count += 1;
        }
        if h.name.eq_ignore_ascii_case("transfer-encoding")
            || (h.name.eq_ignore_ascii_case("content-length") && h.value != b"0")
        {
            return None;
        }
    }
    let (path, query) = req.path?.split_once('?')?;
    (host_count == 1 && path == CALLBACK).then(|| query.to_owned())
}

fn browser_reply(socket: &mut TcpStream, status: u16) {
    let (line, body) = match status {
        200 => ("200 OK", "Connected to DANDORI. You can close this tab."),
        404 => ("404 Not Found", "Not found."),
        _ => (
            "400 Bad Request",
            "Could not sign in. Return to DANDORI Settings.",
        ),
    };
    if socket
        .set_write_timeout(Some(Duration::from_secs(2)))
        .is_err()
    {
        return;
    }
    let _ = write!(
        socket,
        "HTTP/1.1 {line}\r\nConnection: close\r\n\
         Content-Type: text/plain; charset=utf-8\r\nContent-Length: {}\r\n\
         Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n\
         Content-Security-Policy: default-src 'none'; frame-ancestors 'none'\r\n\r\n{body}",
        body.len()
    );
}

fn send(out: &mut dyn Write, v: &Value) -> Result<()> {
    let mut line = Zeroizing::new(serde_json::to_vec(v).map_err(|_| Failure::Host)?);
    line.push(b'\n');
    out.write_all(&line)?;
    out.flush()?;
    Ok(())
}

// Wait for an explicit OS vault acknowledgement before indicating success to
// the browser. A dead host or unavailable vault cannot produce a green result.
fn save(input: &mut dyn BufRead, out: &mut dyn Write, data: Value) -> Result<()> {
    send(out, &json!({"grant":data}))?;
    let mut ack = Vec::new();
    input.take(16).read_until(b'\n', &mut ack)?;
    if ack == b"saved\n" {
        Ok(())
    } else {
        Err(Failure::Host)
    }
}

fn authorize(
    cfg: &Profile,
    fetch: &mut Fetch<'_>,
    input: &mut dyn BufRead,
    out: &mut dyn Write,
) -> Result<()> {
    let required = metadata(cfg, fetch)?;
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).map_err(|_| Failure::Network)?;
    let port = listener.local_addr()?.port();
    let grant = Grant::new(port, required)?;
    listener.set_nonblocking(true)?;
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_time()
        .enable_io()
        .build()?;
    let listener = {
        let _enter = runtime.enter();
        tokio::net::TcpListener::from_std(listener)?
    };
    send(out, &json!({"link":grant.link(cfg)}))?;
    let expires = Instant::now() + WINDOW;
    loop {
        let (socket, peer) = runtime
            .block_on(async { tokio::time::timeout_at(expires.into(), listener.accept()).await })
            .map_err(|_| Failure::Timeout)??;
        if !peer.ip().is_loopback() {
            continue;
        }
        let mut socket = socket.into_std()?;
        socket.set_nonblocking(false)?;
        let Some(query) = request_query(&mut socket, port, expires) else {
            browser_reply(&mut socket, 404);
            continue;
        };
        if Instant::now() >= expires {
            return Err(Failure::Timeout);
        }
        let code = match grant.code(cfg, &query) {
            Ok(Some(code)) => Zeroizing::new(code),
            Ok(None) => {
                browser_reply(&mut socket, 400);
                continue;
            }
            Err(e) => {
                browser_reply(&mut socket, 400);
                return Err(e);
            }
        };
        drop(listener);
        let result = exchange(
            cfg,
            fetch,
            &[
                ("grant_type", "authorization_code"),
                ("code", &code),
                ("redirect_uri", &grant.redirect),
                ("code_verifier", &grant.verifier),
            ],
            "",
        )
        .and_then(|token| save(input, out, token));
        browser_reply(&mut socket, if result.is_ok() { 200 } else { 400 });
        return result;
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    mode: String,
    cfg: Profile,
    refresh: Option<String>,
}

fn process(fetch: &mut Fetch<'_>, input: &mut dyn BufRead, out: &mut dyn Write) -> Result<()> {
    let mut line = Zeroizing::new(Vec::new());
    input.take(MAX_INPUT + 1).read_until(b'\n', &mut line)?;
    if !line.ends_with(b"\n") || line.len() as u64 > MAX_INPUT {
        return Err(Failure::Config);
    }
    let request: Request = serde_json::from_slice(&line).map_err(|_| Failure::Config)?;
    let cfg = request.cfg;
    cfg.validate()?;
    match (request.mode.as_str(), request.refresh) {
        ("start", None) => authorize(&cfg, fetch, input, out),
        ("refresh", Some(refresh)) if refresh_valid(&refresh) => {
            let refresh = Zeroizing::new(refresh);
            let result = exchange(
                &cfg,
                fetch,
                &[("grant_type", "refresh_token"), ("refresh_token", &refresh)],
                &refresh,
            )?;
            send(out, &json!({"grant":result}))
        }
        _ => Err(Failure::Config),
    }
}

pub fn run() -> i32 {
    let mut out = io::stdout().lock();
    match process(&mut transport::oauth, &mut io::stdin().lock(), &mut out) {
        Ok(()) => 0,
        Err(Failure::Host) => 1,
        Err(e) => {
            let result = match e {
                Failure::Auth => json!({"error":"auth"}),
                Failure::Timeout => json!({"error":"timeout"}),
                Failure::Network => json!({"error":"network"}),
                Failure::Rate(seconds) => json!({"error":"rate_limit","retry":seconds}),
                _ => json!({"error":"config"}),
            };
            let _ = send(&mut out, &result);
            2
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{io::Cursor, sync::mpsc, thread};
    use url::Url;

    fn profile() -> Value {
        json!({"endpoint":"https://mcp.example.org/mcp","issuer":"https://auth.example.org/tenant",
            "authorization_endpoint":"https://auth.example.org/tenant/login","token_endpoint":"https://auth.example.org/tenant/token",
            "client_id":"dandori","scope":"files.read offline_access"})
    }
    fn resource() -> Value {
        json!({"resource":profile()["endpoint"],"authorization_servers":[profile()["issuer"]]})
    }
    fn issuer() -> Value {
        let c = profile();
        json!({"issuer":c["issuer"],"authorization_endpoint":c["authorization_endpoint"],
            "token_endpoint":c["token_endpoint"],"code_challenge_methods_supported":["S256"],
            "authorization_response_iss_parameter_supported":true})
    }
    fn token() -> Value {
        json!({"access_token":"test.access","expires_in":3600,"token_type":"Bearer","refresh_token":"test-refresh","scope":"files.read"})
    }
    fn response(status: u16, value: Value) -> transport::Response {
        transport::Response {
            status,
            body: value.to_string().into_bytes(),
            media: "application/json".into(),
            retry_after: "75".into(),
        }
    }
    #[test]
    fn profile_rejects_unsafe_fields() {
        let original = profile();
        for (key, value) in [
            ("endpoint", "http://mcp.example.org/"),
            ("issuer", "https://host.example.org/~user/../other"),
            ("token_endpoint", "https://auth.example.org/?a=1"),
            ("authorization_endpoint", "https://auth.example.org:0/"),
            ("scope", "write"),
            ("scope", "admin.all"),
            ("scope", " "),
            ("client_id", "\napproval"),
            ("secret", "unexpected"),
        ] {
            let mut raw = original.clone();
            raw[key] = json!(value);
            if let Ok(parsed) = serde_json::from_value::<Profile>(raw) {
                assert_eq!(parsed.validate(), Err(Failure::Config));
            }
        }
    }
    #[test]
    fn discovery_is_pinned_and_fallback_is_404_only() {
        let cfg: Profile = serde_json::from_value(profile()).unwrap();
        let mut responses = vec![
            response(404, Value::Null),
            response(200, resource()),
            response(404, Value::Null),
            response(404, Value::Null),
            response(200, issuer()),
        ]
        .into_iter();
        let mut seen = Vec::new();
        assert_eq!(
            metadata(&cfg, &mut |url, form| {
                assert!(form.is_none());
                seen.push(url.to_owned());
                Ok(responses.next().unwrap())
            }),
            Ok(true)
        );
        assert_eq!(
            seen[0],
            "https://mcp.example.org/.well-known/oauth-protected-resource/mcp"
        );
        assert_eq!(
            seen.last().unwrap(),
            "https://auth.example.org/tenant/.well-known/openid-configuration"
        );
        for (key, bad) in [
            ("issuer", json!("other")),
            (
                "authorization_endpoint",
                json!("https://unapproved.invalid/"),
            ),
            ("token_endpoint", json!("https://unapproved.invalid/")),
            ("code_challenge_methods_supported", json!(["plain"])),
        ] {
            let mut meta = issuer();
            meta[key] = bad;
            let mut replies = vec![resource(), meta].into_iter();
            assert_eq!(
                metadata(&cfg, &mut |_, _| Ok(response(200, replies.next().unwrap()))),
                Err(Failure::Config)
            );
        }
        assert_eq!(
            metadata(&cfg, &mut |_, _| Ok(response(429, Value::Null))),
            Err(Failure::Rate("75".into()))
        );
    }
    #[test]
    fn callback_context_and_issuer() {
        let cfg: Profile = serde_json::from_value(profile()).unwrap();
        let grant = Grant::new(12345, true).unwrap();
        assert_eq!(grant.code(&cfg, "state=bad&code=x"), Ok(None));
        let state = format!("state={}", grant.state);
        assert_eq!(
            grant.code(&cfg, &format!("{state}&{state}&code=a")),
            Ok(None)
        );
        for query in [
            "code=x",
            "code=x&iss=other",
            "code=x&error=denied&iss=https://auth.example.org/tenant",
            "code=%00&iss=https://auth.example.org/tenant",
        ] {
            assert_eq!(
                grant.code(&cfg, &format!("{state}&{query}")),
                Err(Failure::Auth)
            );
        }
    }
    #[test]
    fn rotating_refresh_and_malformed_grants() {
        let cfg: Profile = serde_json::from_value(profile()).unwrap();
        let check = |reply: Value| {
            exchange(
                &cfg,
                &mut |_, _| Ok(response(200, reply.clone())),
                &[],
                "prior",
            )
        };
        assert_eq!(check(token()).unwrap()["refresh"], "test-refresh");
        let mut unchanged = token();
        unchanged.as_object_mut().unwrap().remove("refresh_token");
        assert_eq!(check(unchanged).unwrap()["refresh"], "prior");
        for (key, bad) in [
            ("token_type", json!("basic")),
            ("access_token", json!("new\nheader")),
            ("scope", json!("files.write")),
            ("scope", Value::Null),
            ("refresh_token", Value::Null),
            ("expires_in", json!(false)),
            ("expires_in", json!(0)),
            ("expires_in", json!(31536001)),
            ("refresh_token", json!("\tbad")),
        ] {
            let mut reply = token();
            reply[key] = bad;
            assert_eq!(check(reply), Err(Failure::Auth));
        }
    }

    #[test]
    fn refresh_uses_only_pinned_token_endpoint_and_preserves_transient_errors() {
        let request = format!(
            "{}\n",
            json!({"mode":"refresh","cfg":profile(),"refresh":"rotate + & /"})
        );
        for (status, expected) in [
            (408, Err(Failure::Network)),
            (502, Err(Failure::Network)),
            (503, Err(Failure::Rate("75".into()))),
            (400, Err(Failure::Auth)),
            (200, Ok(())),
        ] {
            let mut output = Vec::new();
            let mut calls = 0;
            let result = process(
                &mut |url, form| {
                    calls += 1;
                    assert_eq!(url, profile()["token_endpoint"]);
                    let fields: HashMap<_, _> =
                        form_urlencoded::parse(form.unwrap().as_bytes()).collect();
                    assert_eq!(fields["grant_type"], "refresh_token");
                    assert_eq!(fields["refresh_token"], "rotate + & /");
                    assert_eq!(fields["resource"], profile()["endpoint"].as_str().unwrap());
                    assert_eq!(
                        fields["client_id"],
                        profile()["client_id"].as_str().unwrap()
                    );
                    Ok(response(status, token()))
                },
                &mut Cursor::new(request.as_bytes()),
                &mut output,
            );
            assert_eq!(result, expected);
            assert_eq!(calls, 1);
            if result.is_ok() {
                let packet: Value = serde_json::from_slice(&output).unwrap();
                assert_eq!(packet["grant"]["refresh"], "test-refresh");
                assert_eq!(packet["grant"]["validity"], 3600);
            } else {
                assert!(output.is_empty());
            }
        }
    }

    #[test]
    fn malformed_worker_commands_never_start_discovery() {
        for request in [
            format!("{}\n", json!({"mode":"refresh", "cfg":profile()})),
            format!(
                "{}\n",
                json!({"mode":"start", "cfg":profile(), "secret":"unexpected"})
            ),
            format!(
                "{}\n",
                json!({"mode":"refresh", "cfg":profile(), "refresh":"\n"})
            ),
            format!("{}", json!({"mode":"start", "cfg":profile()})),
            format!("{}\n", " ".repeat(MAX_INPUT as usize)),
        ] {
            let mut output = Vec::new();
            assert_eq!(
                process(
                    &mut |_, _| panic!("unexpected discovery"),
                    &mut Cursor::new(request.into_bytes()),
                    &mut output,
                ),
                Err(Failure::Config)
            );
            assert!(output.is_empty());
        }
    }

    struct Messages(mpsc::Sender<String>);
    impl Write for Messages {
        fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
            self.0
                .send(String::from_utf8(bytes.to_vec()).unwrap())
                .unwrap();
            Ok(bytes.len())
        }
        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }

    fn callback(port: u16, host: &str, query: &str) -> String {
        let mut socket = TcpStream::connect((Ipv4Addr::LOCALHOST, port)).unwrap();
        socket
            .set_read_timeout(Some(Duration::from_secs(4)))
            .unwrap();
        write!(
            socket,
            "GET {CALLBACK}?{query} HTTP/1.1\r\nHost: {host}\r\n\r\n"
        )
        .unwrap();
        let mut result = String::new();
        socket.read_to_string(&mut result).unwrap();
        result
    }
    #[test]
    fn authorize_over_real_loopback_with_mock_identity_and_vault() {
        for saved in [true, false] {
            let (tx, rx) = mpsc::channel();
            let worker = thread::spawn(move || {
                let mut input = Cursor::new(format!(
                    "{}\n{}",
                    json!({"mode":"start","cfg":profile()}),
                    if saved { "saved\n" } else { "" }
                ));
                let mut proof = None;
                let result = process(
                    &mut |url, form| {
                        let data = if url.contains("oauth-protected-resource") {
                            resource()
                        } else if url.contains("oauth-authorization-server") {
                            issuer()
                        } else {
                            assert_eq!(url, profile()["token_endpoint"]);
                            let fields: HashMap<_, _> =
                                form_urlencoded::parse(form.unwrap().as_bytes()).collect();
                            assert_eq!(fields["code"], "example-code");
                            assert_eq!(fields["grant_type"], "authorization_code");
                            assert_eq!(fields["resource"], "https://mcp.example.org/mcp");
                            proof = Some(
                                URL_SAFE_NO_PAD
                                    .encode(Sha256::digest(fields["code_verifier"].as_bytes())),
                            );
                            token()
                        };
                        Ok(response(200, data))
                    },
                    &mut input,
                    &mut Messages(tx),
                );
                (proof, result)
            });
            let msg: Value =
                serde_json::from_str(&rx.recv_timeout(Duration::from_secs(4)).unwrap()).unwrap();
            let url = Url::parse(msg["link"].as_str().unwrap()).unwrap();
            let params: HashMap<_, _> = url.query_pairs().collect();
            let port = Url::parse(&params["redirect_uri"]).unwrap().port().unwrap();
            assert!(!params.contains_key("code_verifier"));
            let host = format!("127.0.0.1:{port}");
            let query = format!(
                "state={}&code=example-code&iss=https://auth.example.org/tenant",
                params["state"]
            );
            assert!(callback(port, "other.invalid", &query).starts_with("HTTP/1.1 404"));
            assert!(callback(port, &host, "state=wrong").starts_with("HTTP/1.1 400"));
            let reply = callback(port, &host, &query);
            assert!(reply.starts_with(if saved {
                "HTTP/1.1 200"
            } else {
                "HTTP/1.1 400"
            }));
            assert!(reply.contains("Cache-Control: no-store"));
            assert!(!reply.contains("example-code") && !reply.contains("test.access"));
            let message: Value = serde_json::from_str(&rx.recv().unwrap()).unwrap();
            assert_eq!(message["grant"]["token"], "test.access");
            let (proof, result) = worker.join().unwrap();
            assert_eq!(proof.unwrap(), params["code_challenge"]);
            assert_eq!(result.is_ok(), saved);
        }
    }
}
