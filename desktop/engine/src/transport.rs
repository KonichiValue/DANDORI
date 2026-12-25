//! One HTTPS client per short-lived connector process. The endpoint and
//! bearer are bound once, never passed on the command line or to SQLite.
//! The standalone OAuth helper shares the TLS policy, not a session.
use base64::{engine::general_purpose::STANDARD, Engine};
use reqwest::{
    blocking::{Client, ClientBuilder},
    header::{HeaderMap, HeaderValue, ACCEPT, AUTHORIZATION, CACHE_CONTROL, CONTENT_TYPE},
    redirect, retry,
};
use serde_json::{json, Value};
use std::{
    io::{self, BufRead, BufReader, Read, Write},
    time::{Duration, Instant},
};
use url::Url;

const MAX_BODY: usize = 4 * 1024 * 1024;
const MAX_COMMAND: u64 = 1024 * 1024;
const MAX_SESSION: Duration = Duration::from_secs(45);
const MODERN: &str = "2026-07-28";

#[derive(Debug, PartialEq)]
pub enum Failure {
    Network,
    Timeout,
    Limit,
    Invalid,
}
type Result<T> = std::result::Result<T, Failure>;
impl From<reqwest::Error> for Failure {
    fn from(err: reqwest::Error) -> Self {
        if err.is_timeout() {
            Self::Timeout
        } else {
            Self::Network
        }
    }
}
impl From<io::Error> for Failure {
    fn from(err: io::Error) -> Self {
        if err.kind() == io::ErrorKind::TimedOut {
            Self::Timeout
        } else {
            Self::Network
        }
    }
}

pub struct Response {
    pub status: u16,
    pub media: String,
    pub retry_after: String,
    pub body: Vec<u8>,
}

fn builder() -> ClientBuilder {
    Client::builder()
        .https_only(true)
        .http1_only()
        .no_proxy()
        .redirect(redirect::Policy::none())
        .retry(retry::never())
        .no_gzip()
        .no_brotli()
        .no_zstd()
        .no_deflate()
        .connect_timeout(Duration::from_secs(10))
        .timeout(Duration::from_secs(10))
}

// Match the application's explicit endpoint policy. Do not let URL parsing
// turn a shorthand host, encoded path or dot segment into a different target.
pub(crate) fn endpoint(raw: &str) -> Result<Url> {
    let rest = raw.strip_prefix("https://").ok_or(Failure::Invalid)?;
    let (authority, path) = rest.split_once('/').unwrap_or((rest, ""));
    let (host, port) = authority.split_once(':').unwrap_or((authority, ""));
    if raw.len() > 1024
        || host.is_empty()
        || !host
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'.' | b'-'))
        || (authority.contains(':')
            && (port.is_empty() || port.len() > 5 || !port.bytes().all(|c| c.is_ascii_digit())))
        || !path
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"._~/-".contains(&c))
        || path.split('/').any(|s| matches!(s, "." | ".."))
    {
        return Err(Failure::Invalid);
    }
    let url = Url::parse(raw).map_err(|_| Failure::Invalid)?;
    if url.port() == Some(0) || !url.host_str().is_some_and(|s| s.eq_ignore_ascii_case(host)) {
        return Err(Failure::Invalid);
    }
    Ok(url)
}

fn header<'a>(headers: &'a HeaderMap, name: &'static str) -> Result<&'a str> {
    let mut values = headers.get_all(name).iter();
    let Some(v) = values.next() else {
        return Ok("");
    };
    if values.next().is_some() {
        return Err(Failure::Invalid);
    }
    v.to_str().map_err(|_| Failure::Invalid)
}

#[derive(PartialEq)]
enum ReplyKind {
    Discovery,
    Mcp,
    OAuth,
}

fn receive(
    response: reqwest::blocking::Response,
    limit: usize,
    kind: ReplyKind,
) -> Result<Response> {
    let status = response.status().as_u16();
    let headers = response.headers();
    let media = header(headers, "content-type")?
        .split(';')
        .next()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    let retry_after = header(headers, "retry-after")?;
    let retry_after = if retry_after.len() <= 128 {
        retry_after.to_owned()
    } else {
        String::new()
    };
    let mut body = Vec::new();
    // Do not parse or relay provider error text. An initial MCP 400 is
    // inspected by the strict legacy negotiation parser in the adapter.
    if status == 200 || (kind == ReplyKind::Discovery && status == 400) {
        let mut input = response.take((limit + 1) as u64);
        if kind != ReplyKind::OAuth && status == 200 && media == "text/event-stream" {
            body = read_stream(BufReader::new(input), limit)?;
        } else {
            input.read_to_end(&mut body)?;
            if body.len() > limit {
                return Err(Failure::Limit);
            }
        }
    }
    Ok(Response {
        status,
        media,
        retry_after,
        body,
    })
}

fn read_stream(mut input: impl BufRead, limit: usize) -> Result<Vec<u8>> {
    // Stop as soon as a terminal event arrives. Preserve the original bytes
    // so the strict decoder can still detect duplicate keys and invalid JSON.
    let mut raw = Vec::new();
    let mut event = Vec::new();
    let mut progress = 0;
    loop {
        let start = raw.len();
        let n = input.read_until(b'\n', &mut raw)?;
        if raw.len() > limit {
            return Err(Failure::Limit);
        }
        if n == 0 {
            return Err(Failure::Invalid);
        }
        let line = &raw[start..];
        if let Some(data) = line.strip_prefix(b"data:") {
            event.extend_from_slice(data);
        } else if !event.is_empty() && line.iter().all(u8::is_ascii_whitespace) {
            let obj: Value = serde_json::from_slice(&event).map_err(|_| Failure::Invalid)?;
            if obj.get("id").is_some() || obj.get("result").is_some() || obj.get("error").is_some()
            {
                return Ok(raw);
            }
            if !obj["method"].is_string() {
                return Err(Failure::Invalid);
            }
            progress += 1;
            if progress > 256 {
                return Err(Failure::Limit);
            }
            event.clear();
        }
    }
}

pub fn oauth(url: &str, form: Option<&str>) -> Result<Response> {
    let url = endpoint(url)?;
    request_oauth(&builder().build()?, url, form)
}

fn request_oauth(client: &Client, url: Url, form: Option<&str>) -> Result<Response> {
    let request = if let Some(form) = form {
        if !form.is_ascii() || form.len() > MAX_COMMAND as usize {
            return Err(Failure::Invalid);
        }
        client
            .post(url)
            .header(CONTENT_TYPE, "application/x-www-form-urlencoded")
            .body(form.to_owned())
    } else {
        client.get(url)
    };
    let response = request
        .header(ACCEPT, "application/json")
        .header(CACHE_CONTROL, "no-store")
        .timeout(Duration::from_secs(8))
        .send()?;
    receive(response, 65536, ReplyKind::OAuth)
}

struct Session {
    client: Client,
    endpoint: Url,
    authorization: HeaderValue,
    session: Option<HeaderValue>,
    deadline: Instant,
    remaining: usize,
    sequence: u64,
}
impl Session {
    fn new(client: Client, open: &Value) -> Result<Self> {
        let endpoint = endpoint(open["endpoint"].as_str().ok_or(Failure::Invalid)?)?;
        let token = open["token"].as_str().ok_or(Failure::Invalid)?;
        if token.is_empty()
            || token.len() > 16384
            || !token
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"._~+/=-".contains(&c))
        {
            return Err(Failure::Invalid);
        }
        let mut authorization =
            HeaderValue::from_str(&format!("Bearer {token}")).map_err(|_| Failure::Invalid)?;
        authorization.set_sensitive(true);
        Ok(Self {
            client,
            endpoint,
            authorization,
            session: None,
            deadline: Instant::now() + MAX_SESSION,
            remaining: 4 * MAX_BODY,
            sequence: 0,
        })
    }

    fn exchange(&mut self, command: &Value) -> Result<Value> {
        let version = command["version"].as_str().ok_or(Failure::Invalid)?;
        if !matches!(version, MODERN | "2025-11-25" | "2025-06-18" | "2025-03-26") {
            return Err(Failure::Invalid);
        }
        let timeout =
            Duration::from_millis(command["timeout_ms"].as_u64().ok_or(Failure::Invalid)?)
                .min(self.deadline.saturating_duration_since(Instant::now()))
                .min(Duration::from_secs(10));
        if timeout.is_zero() {
            return Err(Failure::Timeout);
        }
        let release = command["release"] == true;
        let mut request = if release {
            if self.session.is_none() || version == MODERN {
                return Err(Failure::Invalid);
            }
            self.client.delete(self.endpoint.clone())
        } else {
            self.client.post(self.endpoint.clone())
        };
        request = request
            .header(AUTHORIZATION, self.authorization.clone())
            .header(CONTENT_TYPE, "application/json")
            .header(ACCEPT, "application/json, text/event-stream")
            .header("Mcp-Protocol-Version", version)
            .timeout(timeout);
        if let Some(session) = &self.session {
            request = request.header("Mcp-Session-Id", session.clone());
        }
        let mut initialize = false;
        if !release {
            self.sequence += 1;
            let wire = command["body"].as_str().ok_or(Failure::Invalid)?;
            let rpc: Value = serde_json::from_str(wire).map_err(|_| Failure::Invalid)?;
            let method = rpc["method"].as_str().ok_or(Failure::Invalid)?;
            if rpc["jsonrpc"] != "2.0"
                || !rpc["params"].is_object()
                || !matches!(
                    method,
                    "tools/list" | "tools/call" | "initialize" | "notifications/initialized"
                )
                || (method == "notifications/initialized" && rpc.get("id").is_some())
                || (method != "notifications/initialized"
                    && rpc["id"].as_u64() != Some(self.sequence))
                || (self.sequence == 1 && method != "tools/list")
            {
                return Err(Failure::Invalid);
            }
            initialize = method == "initialize";
            if initialize && (self.sequence != 2 || version == MODERN) {
                return Err(Failure::Invalid);
            }
            if version == MODERN {
                request = request.header("Mcp-Method", method);
            }
            if method == "tools/call" {
                let name = rpc["params"]["name"].as_str().ok_or(Failure::Invalid)?;
                if !crate::protocol::read_name(name) {
                    return Err(Failure::Invalid);
                }
                if version == MODERN {
                    request = request.header("Mcp-Name", name);
                }
            }
            request = request.body(wire.to_owned());
        }
        let response = request.send()?;
        if release {
            return Ok(Value::Null);
        }
        if initialize && response.status() == 200 {
            let session = header(response.headers(), "mcp-session-id")?;
            if !session.is_empty() {
                if session.len() > 512 || !session.bytes().all(|b| b.is_ascii_graphic()) {
                    return Err(Failure::Invalid);
                }
                let mut value = HeaderValue::from_str(session).map_err(|_| Failure::Invalid)?;
                value.set_sensitive(true);
                self.session = Some(value);
            }
        }
        let kind = if self.sequence == 1 {
            ReplyKind::Discovery
        } else {
            ReplyKind::Mcp
        };
        let r = receive(response, self.remaining.min(MAX_BODY), kind)?;
        self.remaining -= r.body.len();
        Ok(
            json!({"status":r.status,"media":r.media,"retry_after":r.retry_after,
            "session":self.session.is_some(),"body":STANDARD.encode(r.body)}),
        )
    }
}

fn serve(mut input: impl BufRead, mut output: impl Write) -> Result<()> {
    let mut session: Option<Session> = None;
    let mut line = Vec::new();
    loop {
        line.clear();
        if input
            .by_ref()
            .take(MAX_COMMAND + 1)
            .read_until(b'\n', &mut line)?
            == 0
        {
            return Ok(());
        }
        if line.len() as u64 > MAX_COMMAND || line.last() != Some(&b'\n') {
            return Err(Failure::Limit);
        }
        let cmd: Value = serde_json::from_slice(&line).map_err(|_| Failure::Invalid)?;
        if let Some(worker) = session.as_mut() {
            if cmd.get("endpoint").is_some() || cmd.get("token").is_some() {
                return Err(Failure::Invalid);
            }
            let data = worker.exchange(&cmd)?;
            serde_json::to_writer(&mut output, &data).map_err(|_| Failure::Network)?;
            output.write_all(b"\n")?;
            output.flush()?;
            if data.is_null() {
                return Ok(());
            }
        } else {
            session = Some(Session::new(builder().build()?, &cmd)?);
        }
    }
}
pub fn run() -> i32 {
    match serve(io::stdin().lock(), io::stdout().lock()) {
        Ok(()) => 0,
        Err(Failure::Network) => 1,
        Err(Failure::Timeout) => 2,
        Err(Failure::Limit) => 3,
        Err(Failure::Invalid) => 4,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rustls::{pki_types::PrivatePkcs8KeyDer, ServerConfig, ServerConnection, StreamOwned};
    use std::{net::TcpListener, sync::Arc, thread};

    // A fresh localhost-only server per fixture. The certificate is trusted
    // solely by this test client. Neither production branch accepts a CA path.
    fn fixture(replies: Vec<String>) -> (Client, String, thread::JoinHandle<Vec<String>>) {
        let key = rcgen::generate_simple_self_signed(vec!["127.0.0.1".to_owned()]).unwrap();
        let cert = reqwest::Certificate::from_der(key.cert.der()).unwrap();
        let client = builder()
            .tls_built_in_root_certs(false)
            .add_root_certificate(cert)
            .build()
            .unwrap();
        // Match reqwest 0.12's TLS provider for this loopback-only fixture.
        #[allow(
            deprecated,
            reason = "ring has no post-quantum provider for the test server"
        )]
        let provider = rustls::crypto::ring::default_provider();
        let server = Arc::new(
            ServerConfig::builder_with_provider(Arc::new(provider))
                .with_safe_default_protocol_versions()
                .unwrap()
                .with_no_client_auth()
                .with_single_cert(
                    vec![key.cert.der().clone()],
                    PrivatePkcs8KeyDer::from(key.signing_key.serialize_der()).into(),
                )
                .unwrap(),
        );
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("https://{}/fixture", listener.local_addr().unwrap());
        let guard = thread::spawn(move || {
            let mut captured = Vec::new();
            for reply in replies {
                let (socket, _) = listener.accept().unwrap();
                socket
                    .set_read_timeout(Some(Duration::from_secs(4)))
                    .unwrap();
                let tls = ServerConnection::new(Arc::clone(&server)).unwrap();
                let mut input = BufReader::new(StreamOwned::new(tls, socket));
                let mut request = String::new();
                loop {
                    let mut line = String::new();
                    assert!(input.read_line(&mut line).unwrap() > 0);
                    request.push_str(&line);
                    if line == "\r\n" {
                        break;
                    }
                }
                let mut body = vec![
                    0;
                    request
                        .lines()
                        .filter_map(|line| line.split_once(':'))
                        .find_map(|(k, v)| {
                            k.eq_ignore_ascii_case("content-length")
                                .then(|| v.trim().parse::<usize>().unwrap())
                        })
                        .unwrap_or(0)
                ];
                input.read_exact(&mut body).unwrap();
                request.push_str(std::str::from_utf8(&body).unwrap());
                captured.push(request);
                input.get_mut().write_all(reply.as_bytes()).unwrap();
                input.get_mut().flush().unwrap();
            }
            captured
        });
        (client, url, guard)
    }
    fn response(status: u16, extra: &str, body: &str) -> String {
        format!("HTTP/1.1 {status} Test\r\nConnection: close\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: {}\r\n{extra}\r\n{body}",body.len())
    }
    fn command(id: u64, method: &str, version: &str) -> Value {
        let mut rpc = json!({"jsonrpc":"2.0","id":id,"method":method,"params":{}});
        if method == "tools/call" {
            rpc["params"] = json!({"name":"get_notes","arguments":{"q":"確認"}});
        }
        if method == "notifications/initialized" {
            rpc.as_object_mut().unwrap().remove("id");
        }
        json!({"timeout_ms":3000,"version":version,"body":rpc.to_string()})
    }
    #[test]
    fn fixed_endpoint_and_limits() {
        for raw in [
            "http://127.0.0.1",
            "https://127.1/",
            "https://a@b/",
            "https://a:0/",
            "https://a:99999/",
            "https://a/../b",
            "https://a/%2e/b",
            "https://a/?q=x",
            "https://a/#x",
            "https://a/b\n",
        ] {
            assert_eq!(endpoint(raw), Err(Failure::Invalid));
        }
        assert!(endpoint("https://example.org:443/v1/mcp").is_ok());
        let long = b"data: too long\n\n";
        assert_eq!(read_stream(&long[..], 10), Err(Failure::Limit));
        let progress = "data: {\"method\":\"progress\"}\n\n".repeat(257);
        assert_eq!(
            read_stream(progress.as_bytes(), MAX_BODY),
            Err(Failure::Limit)
        );
        let truncated = b"data: {\"id\":1}\n";
        assert_eq!(read_stream(&truncated[..], MAX_BODY), Err(Failure::Invalid));
    }
    #[test]
    fn authenticated_tls_session_and_terminal_event() -> Result<()> {
        let body="data: {\"method\":\"notifications/progress\"}\n\ndata: {\"jsonrpc\":\"2.0\",\"id\":2,\"result\":{}}\r\n\r\n";
        let stream=format!("HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: text/event-stream\r\n\r\n{body}data: ignored\n\n");
        let (client, url, w) = fixture(vec![response(200, "", "{}"), stream]);
        let mut worker = Session::new(client, &json!({"endpoint":url,"token":"example-token"}))?;
        worker.exchange(&command(1, "tools/list", MODERN))?;
        let event = worker.exchange(&command(2, "tools/call", MODERN))?;
        assert_eq!(event["body"], STANDARD.encode(body));
        assert_eq!(event["media"], "text/event-stream");
        let requests = w.join().unwrap();
        assert!(requests
            .iter()
            .all(|request| request.starts_with("POST /fixture ")
                && request
                    .to_ascii_lowercase()
                    .contains("authorization: bearer example-token\r\n")));
        assert!(requests[0]
            .to_ascii_lowercase()
            .contains("mcp-method: tools/list\r\n"));
        assert!(requests[1]
            .to_ascii_lowercase()
            .contains("mcp-name: get_notes\r\n"));
        assert!(requests[1].contains("確認"));
        Ok(())
    }
    #[test]
    fn legacy_session_is_confined_to_the_helper() -> Result<()> {
        let (client, url, w) = fixture(vec![
            response(400, "", "{}"),
            response(200, "Mcp-Session-Id: temp-session\r\n", "{}"),
            response(202, "", ""),
            response(204, "", ""),
        ]);
        let mut worker = Session::new(client, &json!({"endpoint":url,"token":"example-token"}))?;
        let legacy = "2025-11-25";
        let close = json!({"version":legacy,"release":true,"timeout_ms":3000});
        assert_eq!(worker.exchange(&close), Err(Failure::Invalid));
        worker.exchange(&command(1, "tools/list", MODERN))?;
        let result = worker.exchange(&command(2, "initialize", legacy))?;
        assert_eq!(result["session"], true);
        assert!(!result.to_string().contains("temp-session"));
        worker.exchange(&command(3, "notifications/initialized", legacy))?;
        worker.exchange(&close)?;
        let requests = w.join().unwrap();
        assert!(requests[2..].iter().all(|request| request
            .to_ascii_lowercase()
            .contains("mcp-session-id: temp-session\r\n")));
        assert!(requests[3].starts_with("DELETE /fixture "));
        Ok(())
    }
    #[test]
    fn no_redirect_or_error_body_relay() -> Result<()> {
        let (client, url, w) = fixture(vec![
            response(302, "Location: /other\r\n", "private"),
            response(429, "Retry-After: 60\r\n", "private"),
            response(400, "", "private"),
        ]);
        let mut worker = Session::new(client, &json!({"endpoint":url,"token":"example-token"}))?;
        let redirect = worker.exchange(&command(1, "tools/list", MODERN))?;
        assert_eq!(redirect["status"], 302);
        assert_eq!(redirect["body"], "");
        let limited = worker.exchange(&command(2, "tools/list", MODERN))?;
        assert_eq!(limited["retry_after"], "60");
        assert_eq!(limited["body"], "");
        let invalid = worker.exchange(&command(3, "tools/list", MODERN))?;
        assert_eq!(invalid["body"], "");
        assert_eq!(w.join().unwrap().len(), 3);
        Ok(())
    }
    #[test]
    fn oauth_forms_are_isolated_and_bounded() -> Result<()> {
        let (client, url, w) = fixture(vec![
            response(200, "", "{}"),
            response(200, "", "{}"),
            response(200, "", &"x".repeat(65537)),
        ]);
        let target = endpoint(&url)?;
        assert_eq!(request_oauth(&client, target.clone(), None)?.body, b"{}");
        assert_eq!(
            request_oauth(&client, target.clone(), Some("code=private"))?.status,
            200
        );
        assert!(matches!(
            request_oauth(&client, target, None),
            Err(Failure::Limit)
        ));
        let requests = w.join().unwrap();
        assert!(requests[0].starts_with("GET /fixture "));
        assert!(requests[1].starts_with("POST /fixture "));
        assert!(requests[1].ends_with("code=private"));
        assert!(requests
            .iter()
            .all(|request| !request.to_ascii_lowercase().contains("authorization:")));
        Ok(())
    }
}
