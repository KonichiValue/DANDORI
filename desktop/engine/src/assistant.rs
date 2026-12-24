//! One reviewed request per process. Keep assistant I/O and its timeout off the
//! SQLite owner's pipe, so a blocked model never delays refreshes or edits.
use crate::packet;
use serde_json::Value;
use std::{
    env,
    io::{self, Read, Write},
    path::PathBuf,
    process::{Child, Command, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

const MAX_REQUEST: u64 = 1024 * 1024;
const MAX_RESPONSE: u64 = 131_072;
const DEADLINE: Duration = Duration::from_secs(90);

#[derive(Debug, PartialEq)]
enum Failure {
    Unavailable,
    Timeout,
    Oversize,
    Invalid,
}
impl From<io::Error> for Failure {
    fn from(_: io::Error) -> Self {
        Self::Unavailable
    }
}
impl From<serde_json::Error> for Failure {
    fn from(_: serde_json::Error) -> Self {
        Self::Unavailable
    }
}
type Result<T> = std::result::Result<T, Failure>;

fn command(binary: PathBuf, envelope: &Value) -> Result<Command> {
    if !binary.is_absolute() || !binary.is_file() {
        return Err(Failure::Unavailable);
    }
    // Windows .cmd and .bat shims may invoke a shell even through Command.
    #[cfg(windows)]
    if !binary
        .extension()
        .is_some_and(|ext| ext.eq_ignore_ascii_case("exe"))
    {
        return Err(Failure::Unavailable);
    }
    let prompt = packet::prompt(&envelope["role"]).ok_or(Failure::Unavailable)?;
    let mut cmd = Command::new(binary);
    cmd.env_clear();
    for name in [
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "SYSTEMROOT",
        "WINDIR",
        "USERPROFILE",
        "TMP",
        "TEMP",
        "TMPDIR",
        "NODE_EXTRA_CA_CERTS",
        "SSL_CERT_FILE",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_KEY",
    ] {
        if let Some(value) = env::var_os(name) {
            cmd.env(name, value);
        }
    }
    cmd.env("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
        .env("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY", "0")
        .env("CLAUDE_CODE_SKIP_PROMPT_HISTORY", "1")
        .args([
            "--bare",
            "--print",
            "--no-session-persistence",
            "--disable-slash-commands",
            "--permission-mode",
            "dontAsk",
            "--tools",
            "",
            "--strict-mcp-config",
            "--mcp-config",
            r#"{"mcpServers":{}}"#,
            "--disallowedTools",
            "mcp__*",
            "--max-turns",
            "2",
            "--output-format",
            "json",
            "--json-schema",
        ])
        .arg(packet::schema().to_string())
        .args(["--system-prompt", &prompt]);
    if !envelope["model"].is_null() {
        let name = envelope["model"].as_str().ok_or(Failure::Unavailable)?;
        if name.len() > 151
            || !name
                .as_bytes()
                .first()
                .is_some_and(u8::is_ascii_alphanumeric)
            || !name
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"_.:/-".contains(&c))
        {
            return Err(Failure::Unavailable);
        }
        cmd.args(["--model", name]);
    }
    Ok(cmd)
}

// Assign this one-shot runner *before* launching the assistant so even its
// earliest descendants belong to the job. The handle stays alive until exit.
#[cfg(windows)]
fn contain_runner() -> Result<()> {
    use windows_sys::Win32::{
        Foundation::CloseHandle,
        System::{
            JobObjects::{
                AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
                SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
                JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
            },
            Threading::GetCurrentProcess,
        },
    };
    // SAFETY: anonymous non-inheritable job, valid current process pseudo-handle,
    // and a zeroed fixed-size buffer of exactly the documented information type.
    unsafe {
        let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
        if job.is_null() {
            return Err(Failure::Unavailable);
        }
        let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            (&info as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
            std::mem::size_of_val(&info) as u32,
        ) == 0
            || AssignProcessToJobObject(job, GetCurrentProcess()) == 0
        {
            CloseHandle(job);
            return Err(Failure::Unavailable);
        }
    }
    Ok(())
}

struct ChildGuard(Child);
impl Drop for ChildGuard {
    fn drop(&mut self) {
        #[cfg(unix)]
        {
            // SAFETY: process_group(0) creates a distinct group whose leader is
            // the direct child. Never signal the host application's own group.
            if let Ok(pid) = i32::try_from(self.0.id()) {
                if pid > 1 {
                    unsafe {
                        libc::kill(-pid, libc::SIGKILL);
                    }
                }
            }
        }
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

enum Event {
    Written,
    Read(Vec<u8>),
}

fn bounded(mut cmd: Command, input: Vec<u8>, timeout: Duration) -> Result<Vec<u8>> {
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }
    let end = Instant::now() + timeout;
    let mut child = ChildGuard(
        cmd.stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()?,
    );
    let mut stdin = child.0.stdin.take().ok_or(Failure::Unavailable)?;
    let stdout = child.0.stdout.take().ok_or(Failure::Unavailable)?;
    // Drain while writing. The deadline covers blocked stdin, excessive output,
    // inherited pipes and children that close stdout but then refuse to exit.
    let (tx, rx) = mpsc::channel::<Result<Event>>();
    let sender = tx.clone();
    thread::Builder::new().spawn(move || {
        let sent = stdin.write_all(&input);
        drop(stdin);
        let _ = sender.send(sent.map(|_| Event::Written).map_err(Failure::from));
    })?;
    thread::Builder::new().spawn(move || {
        let mut buf = Vec::new();
        let result = match stdout.take(MAX_RESPONSE + 1).read_to_end(&mut buf) {
            Ok(n) if n as u64 > MAX_RESPONSE => Err(Failure::Oversize),
            Ok(_) => Ok(Event::Read(buf)),
            Err(_) => Err(Failure::Unavailable),
        };
        let _ = tx.send(result);
    })?;
    let mut output = None;
    for _ in 0..2 {
        match rx.recv_timeout(end.saturating_duration_since(Instant::now())) {
            Ok(event) => match event? {
                Event::Read(buf) => output = Some(buf),
                Event::Written => {}
            },
            Err(mpsc::RecvTimeoutError::Disconnected) => return Err(Failure::Unavailable),
            Err(mpsc::RecvTimeoutError::Timeout) => return Err(Failure::Timeout),
        }
    }
    loop {
        if let Some(status) = child.0.try_wait()? {
            if !status.success() {
                return Err(Failure::Unavailable);
            }
            return output.ok_or(Failure::Unavailable);
        }
        if Instant::now() >= end {
            return Err(Failure::Timeout);
        }
        thread::sleep(Duration::from_millis(10));
    }
}

fn ask() -> Result<()> {
    let mut raw = Vec::new();
    if io::stdin().take(MAX_REQUEST + 1).read_to_end(&mut raw)? as u64 > MAX_REQUEST {
        return Err(Failure::Unavailable);
    }
    let envelope: Value = serde_json::from_slice(&raw)?;
    let request = packet::reviewed(&envelope).ok_or(Failure::Invalid)?;
    if env::var_os("ANTHROPIC_API_KEY").is_none_or(|k| k.is_empty()) {
        return Err(Failure::Unavailable);
    }
    let binary = env::var_os("DANDORI_REVIEW_CLI").ok_or(Failure::Unavailable)?;
    let cmd = command(PathBuf::from(binary), &envelope)?;
    #[cfg(windows)]
    contain_runner()?;
    let output = bounded(cmd, serde_json::to_vec(request)?, DEADLINE)?;
    // Do not return provider metadata, rejected output or surplus fields to the host.
    let answer = packet::answer(&output, request).ok_or(Failure::Invalid)?;
    serde_json::to_writer(io::stdout().lock(), &answer)?;
    Ok(())
}

pub fn run() -> i32 {
    match ask() {
        Ok(()) => 0,
        Err(Failure::Timeout) => 124,
        Err(Failure::Oversize | Failure::Invalid) => 65,
        Err(Failure::Unavailable) => 1,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn fixture(mode: &str) -> Command {
        let mut cmd = Command::new(env::current_exe().unwrap());
        cmd.args(["--exact", "assistant::tests::offline_helper", "--nocapture"])
            .env("DANDORI_FAKE_BEHAVIOR", mode);
        cmd
    }

    #[test]
    fn offline_helper() {
        match env::var("DANDORI_FAKE_BEHAVIOR").as_deref() {
            Ok("block") => thread::sleep(Duration::from_secs(8)),
            Ok("flood") => {
                let _ = io::stdout().write_all(&vec![b'x'; MAX_RESPONSE as usize + 1]);
            }
            Ok("nonzero") => std::process::exit(7),
            _ => {}
        }
    }

    #[test]
    fn no_commands_from_model_field() {
        let binary = env::current_exe().unwrap();
        for model in ["--tools", "a b", "a\nb", "", "injection;more"] {
            let input = json!({"role":"ce","model":model});
            assert!(command(binary.clone(), &input).is_err());
        }
    }

    #[test]
    fn rejects_nonzero_and_excess_output() {
        assert_eq!(
            bounded(fixture("nonzero"), vec![], Duration::from_secs(5)),
            Err(Failure::Unavailable)
        );
        assert_eq!(
            bounded(fixture("flood"), vec![], Duration::from_secs(5)),
            Err(Failure::Oversize)
        );
    }

    #[test]
    fn timeout_covers_blocked_stdin() {
        let started = Instant::now();
        assert_eq!(
            bounded(
                fixture("block"),
                vec![0; 1_000_000],
                Duration::from_millis(200)
            ),
            Err(Failure::Timeout)
        );
        assert!(started.elapsed() < Duration::from_secs(5));
    }
}
