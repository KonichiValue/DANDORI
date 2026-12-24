"""The setup page's half of the server: where a new DANDORI stands, and the buttons that move it.

serve.py routes `/setup` and `/api/setup/*` here, and `render_setup.py` draws
the page. A new owner runs `./install.sh` once, the app opens on this page, and
everything after that is a click: install Claude Code, connect the model
gateway, connect Asana and Slack, answer the questions, install the app, run
the first refresh.

Two kinds of check, kept apart so the page never hangs on the slow one. The
cheap ones (is there a config, a board, an app) are read on every poll. The
expensive ones (does the credential answer, which MCP grants are live) cost
seconds and may ask 1Password for Touch ID, so they run in a thread when the
page opens or when the owner presses Check again, and the page polls for them.

Anything interactive, the Kraken harness and the profile interview, opens in
Terminal through a `.command` file: driving Terminal through AppleScript needs
an automation grant this process does not have, and `open` does not.

It never sends anything anywhere, and it writes only `config.json`,
`me/profile.md` and the launchd agents, the same files `./setup.py` writes.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

import agent
import launchd
import settings
import setup

ROOT = settings.REPO
LOG = settings.LOGS_DIR / "setup.log"
BOARD = settings.STATE_DIR / "board.json"
SERVERS = ("asana", "slack", "google", "notion")

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
URL_IN = re.compile(r"https://[^\s\"'<>]+")

# Where a fresh install puts things. A server started by launchd has these on its
# PATH already; one started some other way may not, and Claude Code installs
# itself into ~/.local/bin, so a server that cannot see it would report it
# missing a second after installing it.
for extra in (str(Path.home() / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin"):
    if extra not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = os.environ.get("PATH", "") + os.pathsep + extra

probe: dict = {"state": "cold", "phase": "", "at": "", "claude": "",
               "credential": False, "mcps": {}, "kraken": False}
probe_lock = threading.Lock()

work: dict = {"state": "idle", "action": "", "said": "", "url": "", "lines": [], "at": ""}
work_lock = threading.Lock()


# ---------------------------------------------------------------- where it stands

def _probe() -> None:
    kind = agent.Claude()
    has_kraken = bool(shutil.which("kraken"))
    with probe_lock:
        probe.update(phase="claude", kraken=has_kraken)
    if not shutil.which(kind.binary):
        with probe_lock:
            probe.update(claude="", credential=False, mcps={},
                         phase="", state="done", at=datetime.now().strftime("%H:%M"))
        return
    try:
        out = subprocess.run([kind.binary, "--version"], capture_output=True,
                             text=True, timeout=30, stdin=subprocess.DEVNULL)
        ver = (out.stdout or "").strip().split("\n")[0] or "installed"
    except (OSError, subprocess.SubprocessError):
        ver = "installed"
    with probe_lock:
        probe.update(claude=ver, phase="gateway")
    # Asked fresh: the owner may have finished the harness a second ago, and
    # the memo would otherwise answer for the world before it.
    agent.Claude._credential = None
    agent.forget_readiness()
    cred = bool(kind.credential())
    with probe_lock:
        probe.update(credential=cred, phase="connect")
    try:
        mcps = kind.mcp_states()
    except (OSError, subprocess.SubprocessError):
        mcps = {}
    with probe_lock:
        probe.update(mcps=mcps, phase="", state="done",
                     at=datetime.now().strftime("%H:%M"))


def recheck() -> None:
    with probe_lock:
        if probe["state"] == "running":
            return
        probe["state"] = "running"
        probe["phase"] = "claude"

    def run() -> None:
        try:
            _probe()
        except Exception as exc:  # noqa: BLE001  (a thread that raises says nothing)
            with probe_lock:
                probe.update(phase="", state="done",
                             at=datetime.now().strftime("%H:%M"))
            note(f"The check stopped: {exc}")

    threading.Thread(target=run, daemon=True).start()


def ours(job: str) -> bool:
    """Whether the launchd agent for `job` is loaded and runs this checkout."""
    import plistlib

    if launchd.label(job) not in launchd.loaded():
        return False
    try:
        with launchd.plist_path(job).open("rb") as fh:
            return Path(plistlib.load(fh).get("WorkingDirectory", "")) == ROOT
    except (OSError, ValueError):
        return False


def app_path() -> Path:
    name = f"{settings.desk_name()}.app"
    home_app = Path.home() / "Applications" / name
    sys_app = Path("/Applications") / name
    if sys_app.exists() and not home_app.exists():
        return sys_app
    return home_app


def steps() -> list[dict]:
    """Each step's state, in the order the page draws them.

    `done` is green, `todo` is the next thing, `optional` may be skipped, and
    `checking` means the slow probe has not answered yet.
    """
    with probe_lock:
        cold = probe["state"] == "cold"
        p = dict(probe, mcps=dict(probe["mcps"]))
    if cold:
        recheck()
    phase = (p.get("phase") or "claude") if p["state"] != "done" else ""
    have_cfg = setup.CONFIG.exists()
    cfg = setup.load()
    gaps = [g for g in setup.missing(cfg) if "profile.md" not in g and "optional" not in g] if have_cfg else []
    mcps = p["mcps"]
    needed = [n for n in agent.NEEDED_MCPS if mcps.get(n) != "connected"]
    out = []

    def add(ident: str, state: str, said: str, **extra) -> None:
        out.append({"id": ident, "state": state, "said": said, **extra})

    if phase == "claude":
        add("claude", "checking", "Looking for Claude Code")
    else:
        add("claude", "done" if p["claude"] else "todo",
            p["claude"] or "Not installed yet.")
    if phase in ("claude", "gateway"):
        add("gateway", "checking", "Asking the model gateway for a key")
    elif not p["claude"]:
        add("gateway", "todo", "Needs Claude Code first.")
    else:
        add("gateway", "done" if p["credential"] else "todo",
            "Claude Code reaches its models." if p["credential"] else
            "No key yet, or 1Password is locked.")
    if phase in ("claude", "gateway", "connect"):
        add("connect", "checking", "Asking which connections are live", mcps={})
    elif not p["claude"]:
        add("connect", "todo", "Needs Claude Code first.", mcps={})
    else:
        add("connect", "done" if not needed else "todo",
            "Asana and Slack are connected." if not needed else
            f"{agent.human([n.title() for n in needed])} still to connect.",
            mcps={n: mcps.get(n, "missing") for n in SERVERS})
    if not have_cfg:
        add("answers", "todo", "Not answered yet.")
    elif gaps:
        add("answers", "todo", f"{len(gaps)} still to answer.", gaps=gaps)
    else:
        owner_name = (cfg.get("owner") or {}).get("name") or "you"
        add("answers", "done", f"Saved for {owner_name}.")
    add("profile", "done" if _profile_written() else "optional",
        "Written." if _profile_written() else
        "Recommended. The drafts read much more like you with it.")
    app = app_path()
    serving = ours("serve")
    add("app", "done" if app.exists() and serving else "todo",
        f"{app.name} is in your Applications folder." if app.exists() and serving else
        f"{app.name} is not installed yet." if not app.exists() else
        "The page is not set to start at login.")
    add("refresh", "done" if BOARD.exists() else "todo",
        "Your board is built." if BOARD.exists() else "Not run yet.")
    return out


def _profile_written() -> bool:
    """A profile with something of the owner's in it, not only the template."""
    try:
        text = setup.PROFILE.read_text(encoding="utf-8")
    except OSError:
        return False
    return "_e.g." not in text or len(text) > len(setup.PROFILE_EXAMPLE.read_text(encoding="utf-8")) + 600


def state() -> dict:
    with probe_lock:
        cold = probe["state"] == "cold"
    if cold:
        recheck()
    with work_lock:
        busy = dict(work, lines=list(work["lines"]))
    with probe_lock:
        at = probe["at"]
    return {"steps": steps(), "work": busy, "checked_at": at,
            "ready": setup.CONFIG.exists() and BOARD.exists()}


# ---------------------------------------------------------------- the buttons

def set_work(state_: str, action: str = "", said: str = "", url: str = "") -> None:
    with work_lock:
        if state_ == "running" and work.get("action") != action:
            work["lines"] = []
        work.update(state=state_, action=action, said=said, url=url,
                    at=datetime.now().strftime("%H:%M"))


def note(line: str) -> None:
    with work_lock:
        work["lines"] = (work["lines"] + [line])[-14:]
    try:
        LOG.parent.mkdir(exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now():%H:%M:%S} {line}\n")
    except OSError:
        pass


def _stream(action: str, cmd: list[str], said: str, done_said: str,
            timeout: int = 900, use_pty: bool = False) -> None:
    """Run one command, showing its last lines and any link it prints.

    `use_pty=True` runs the child on a pseudo-terminal, which `claude mcp login`
    inside `setup-mcp.sh` requires in order to open the browser and print its
    OAuth approval link rather than refusing non-interactive stdin.
    """
    set_work("running", action, said)
    note(f"$ {' '.join(cmd)}")
    env = agent.Claude()._base_env()
    if use_pty:
        if os.name == "nt":
            set_work("failed", action, "Complete CLI authorisation in your terminal, then check again.")
            return
        import pty

        master, slave = pty.openpty()
        try:
            proc = subprocess.Popen(
                cmd, cwd=ROOT, stdin=slave, stdout=slave, stderr=slave,
                env=env, start_new_session=True,
            )
        except OSError as exc:
            os.close(master)
            set_work("failed", action, f"Could not start: {exc}")
            return
        finally:
            os.close(slave)

        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        buf = ""
        try:
            while True:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk.decode("utf-8", "replace")
                while "\n" in buf or "\r" in buf:
                    sep_pos = min(x for x in (buf.find("\n"), buf.find("\r")) if x >= 0)
                    raw_line = buf[:sep_pos]
                    buf = buf[sep_pos + 1 :]
                    line = ANSI.sub("", raw_line).strip()
                    if not line:
                        continue
                    note(line)
                    found = URL_IN.search(line)
                    if found and action == "connect":
                        set_work(
                            "running",
                            action,
                            "Approve the connection in your browser, then come back here.",
                            found.group(0).rstrip('.,")'),
                        )
        finally:
            timer.cancel()
            try:
                os.close(master)
            except OSError:
                pass
        code = proc.wait()
    else:
        try:
            proc = subprocess.Popen(
                cmd, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, bufsize=1, env=env,
            )
        except OSError as exc:
            set_work("failed", action, f"Could not start: {exc}")
            return
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        try:
            for raw in proc.stdout:
                line = ANSI.sub("", raw).rstrip()
                if not line.strip():
                    continue
                note(line)
                found = URL_IN.search(line)
                if found and action == "connect":
                    set_work("running", action,
                             "Approve the connection in your browser, then come back here.",
                             found.group(0).rstrip(".,)"))
        finally:
            timer.cancel()
        code = proc.wait()

    if code == 0:
        set_work("done", action, done_said)
    else:
        set_work("failed", action, f"Stopped with code {code}. The lines above say why.")
    recheck()


def _terminal(action: str, title: str, body: str, said: str) -> None:
    """Open a Terminal window running `body`, for the steps that ask questions."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="DANDORI-setup-"))
    script = tmp_dir / f"{action}.command"
    done_file = tmp_dir / f"{action}.done"
    script.write_text(
        "#!/bin/zsh\n"
        f'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"\n'
        f"cd {shlex.quote(str(ROOT))}\n"
        f"print -P {shlex.quote(f'%B{title}%b')}\n"
        "print ''\n"
        f"{body}\n"
        f"touch {shlex.quote(str(done_file))}\n"
        "print ''\n"
        "print 'Finished! The setup window in your browser will update automatically.'\n",
        encoding="utf-8",
    )
    script.chmod(0o700)
    try:
        subprocess.run(["open", str(script)], check=True, capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        set_work("failed", action, f"Could not open Terminal: {exc}")
        return
    set_work("running", action, said)

    def watch_done() -> None:
        try:
            deadline = time.time() + 1800
            while time.time() < deadline:
                if done_file.exists():
                    set_work("done", action, "Finished in Terminal. Checking your setup now.")
                    recheck()
                    return
                time.sleep(2)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    threading.Thread(target=watch_done, daemon=True).start()


def _detached(action: str, cmd: list[str], said: str) -> None:
    """Run something that restarts this server, so it must not be our child.

    `./install.sh` and `launchd.py on serve` both stop the page server and start
    a new one. A child writing into a pipe this process holds would die of
    SIGPIPE the moment the server went, half-way through, so it gets its own
    session and writes to the log instead. The page notices the new server by
    its boot id and reloads.
    """
    set_work("running", action, said)
    LOG.parent.mkdir(exist_ok=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(f"{datetime.now():%H:%M:%S} $ {' '.join(cmd)}\n")
        fh.flush()
        try:
            subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=fh,
                             stderr=subprocess.STDOUT, start_new_session=True,
                             env=dict(os.environ, DANDORI_NO_OPEN="1"))
        except OSError as exc:
            set_work("failed", action, f"Could not start: {exc}")


GATEWAY = """\
if ! command -v kraken >/dev/null 2>&1; then
  if command -v brew >/dev/null 2>&1; then
    print 'Installing the Kraken command line first.'
    brew install octoenergy/tap/kraken-cli || exit 1
  else
    print 'The kraken command is not installed, and neither is Homebrew.'
    print 'Ask in #claudecode-help how to install kraken-cli, then try again.'
    exit 1
  fi
fi
kraken ext install ai-harness
kraken ai-harness setup-claude-code
print ''
print 'Checking it works:'
claude --print 'Reply with the single word: connected' || print 'No answer. Is 1Password unlocked?'"""

INTERVIEW = """\
command -v claude >/dev/null 2>&1 || { print 'Claude Code is not installed yet.'; exit 1 }
print 'Claude will look up your Asana and Slack ids and your meetings, then ask'
print 'about how you write to the client. Answer in your own words.'
print 'Type /exit when it says it is done.'
print ''
claude 'follow core/setup/INTERVIEW.md'"""


DEFAULT_OP_REF = "op://Employee/LiteLLM API Key/credential"
OP_REF_RE = re.compile(r"^op://[A-Za-z0-9._/@ -]{1,256}$")


def _chmod_private(path: Path) -> None:
    try:
        path.chmod(0o600)
    except OSError:
        pass


def default_op_ref() -> str:
    """Current `op://...` reference in `~/.claude/settings.json`, or the standard default."""
    try:
        conf = json.loads((Path.home() / ".claude" / "settings.json").read_text(encoding="utf-8"))
        helper = str(conf.get("apiKeyHelper") or "")
        m = re.search(r"""op://[^"'\n\r]+""", helper)
        if m:
            return m.group(0).strip()
    except (OSError, ValueError):
        pass
    return DEFAULT_OP_REF


def connect_gateway(body: dict) -> tuple[int, dict]:
    """Configure `~/.claude/settings.json` for Kraken's LiteLLM gateway directly
    from the browser, fetch the key via 1Password Touch ID, and verify connectivity."""
    op_ref = str(body.get("op_ref") or "").strip() or default_op_ref()
    if not op_ref.startswith("op://"):
        return 400, {"error": "Enter a 1Password reference starting with op:// (for example op://Employee/LiteLLM API Key/credential)."}
    if not OP_REF_RE.fullmatch(op_ref):
        return 400, {"error": "Invalid characters in the 1Password reference."}
    if not shutil.which("op"):
        return 400, {
            "error": "1Password CLI (`op`) is not enabled yet. Open 1Password -> Settings -> Developer and turn on Integrate with 1Password CLI."
        }
    reg = str(body.get("region") or settings.region() or "eu").strip().lower()
    if reg not in ("eu", "us", "apac"):
        reg = settings.region()

    def _run_gateway() -> None:
        set_work("running", "gateway_direct", "Writing gateway settings and asking 1Password for your key…")
        cdir = Path.home() / ".claude"
        cfile = cdir / "settings.json"
        cdir.mkdir(parents=True, exist_ok=True)
        existing: dict = {}
        if cfile.exists():
            try:
                existing = json.loads(cfile.read_text(encoding="utf-8"))
                bak = cfile.with_suffix(".json.bak")
                shutil.copy(cfile, bak)
                _chmod_private(bak)
            except (OSError, ValueError):
                existing = {}
        if not isinstance(existing, dict):
            existing = {}
        env_block = dict(existing.get("env") or {}) if isinstance(existing.get("env"), dict) else {}
        reg_up = reg.upper()
        env_block.update({
            "ANTHROPIC_BASE_URL": "https://litellm.kraken.tech",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": f"claude-low-carbon-{reg}-haiku",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME": f"Haiku ({reg_up})",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": f"claude-low-carbon-{reg}-sonnet",
            "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME": f"Sonnet ({reg_up})",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": f"claude-low-carbon-{reg}-opus",
            "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME": f"Opus ({reg_up})",
            "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1",
            "ENABLE_PROMPT_CACHING_1H": "1",
            "ENABLE_TOOL_SEARCH": "true",
        })
        existing["apiKeyHelper"] = f"op read {shlex.quote(op_ref)}"
        existing["env"] = env_block
        tmp = cfile.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _chmod_private(tmp)
        tmp.replace(cfile)
        note(f"Updated ~/.claude/settings.json ({reg_up} gateway, {op_ref})")

        kind = agent.Claude()
        kind.forget_credential()
        agent.forget_readiness()
        key = kind.credential()
        if not key:
            set_work(
                "failed",
                "gateway_direct",
                "1Password did not return a key. Check that 1Password is unlocked and the item path matches your vault.",
            )
            recheck()
            return
        note("1Password returned the API key. Verifying connection to litellm.kraken.tech…")
        if shutil.which(kind.binary):
            try:
                out = subprocess.run(
                    [
                        kind.binary, "--print", "--model", f"claude-low-carbon-{reg}-haiku",
                        "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                        "--settings", json.dumps({
                            "apiKeyHelper": "printenv ANTHROPIC_API_KEY",
                            "env": {"CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "0"},
                        }),
                        "Reply with the single word: connected",
                    ],
                    cwd=ROOT,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=45,
                    check=False,
                    env=kind.env(),
                )
            except (OSError, subprocess.SubprocessError) as exc:
                set_work("failed", "gateway_direct", f"Could not verify gateway connection: {exc}")
                recheck()
                return
            reply_line = (out.stdout or out.stderr or "").strip().splitlines()
            if reply_line:
                note(reply_line[-1][:160])
            if out.returncode != 0:
                detail = reply_line[-1][:140] if reply_line else f"exit {out.returncode}"
                set_work(
                    "failed",
                    "gateway_direct",
                    f"Gateway check failed ({detail}). Check Zscaler and your LiteLLM API key.",
                )
                recheck()
                return
        set_work("done", "gateway_direct", "Connected to Kraken's model gateway.")
        recheck()

    threading.Thread(target=_run_gateway, daemon=True).start()
    return 202, {"state": "running"}


def get_profile() -> dict:
    """Return the current `profile.md` text (creating it from the template if needed)."""
    cfg = setup.load()
    if not setup.PROFILE.exists():
        with contextlib.redirect_stdout(io.StringIO()):
            setup.profile(cfg)
    try:
        text = setup.PROFILE.read_text(encoding="utf-8")
    except OSError:
        text = setup.PROFILE_EXAMPLE.read_text(encoding="utf-8")
    return {
        "path": settings.client_rel(setup.PROFILE),
        "text": text,
        "written": _profile_written(),
    }


def save_profile(body: dict) -> tuple[int, dict]:
    """Save `profile.md` directly from the setup page's inline editor."""
    text = str(body.get("text") or "").strip()
    if not text:
        return 400, {"error": "Profile cannot be empty."}
    setup.PROFILE.parent.mkdir(parents=True, exist_ok=True)
    if setup.PROFILE.exists():
        bak = setup.PROFILE.with_suffix(".md.bak")
        shutil.copy(setup.PROFILE, bak)
        _chmod_private(bak)
    tmp = setup.PROFILE.with_suffix(".md.tmp")
    tmp.write_text(text + "\n", encoding="utf-8")
    _chmod_private(tmp)
    tmp.replace(setup.PROFILE)
    return 200, {
        "saved": True,
        "written": _profile_written(),
        "path": settings.client_rel(setup.PROFILE),
    }


def _discover_ids() -> None:
    """Look up Asana user/workspace/status-field GIDs and Slack user ID without Terminal."""
    set_work("running", "discover", "Looking up your Asana and Slack IDs in the background…")
    kind = agent.Claude()
    if not shutil.which(kind.binary) or not kind.credential():
        set_work("failed", "discover", "Connect Claude Code and the model gateway first.")
        return
    cfg = setup.load()
    owner_name = str((cfg.get("owner") or {}).get("name") or "").strip()
    owner_email = str((cfg.get("owner") or {}).get("email") or "").strip()
    proj_gids = [p.get("gid") for p in (cfg.get("asana") or {}).get("projects") or [] if isinstance(p, dict) and p.get("gid")]
    prompt = (
        "Using ONLY read-only Asana and Slack MCP tools (ToolSearch first), look up:\n"
        f"1. Asana `get_me` -> user gid and workspace gid (owner: {owner_name} / {owner_email}).\n"
        f"2. Slack `slack_search_users` for `{owner_email or owner_name}` -> Slack member id (starts with U).\n"
        + (
            f"3. In Asana project `{proj_gids[0]}`, call `search_tasks` (limit 1) and `get_task` with "
            "`opt_fields=custom_fields.gid,custom_fields.name,custom_fields.enum_options.gid,"
            "custom_fields.enum_options.name,custom_fields.enum_options.color,custom_fields.enum_options.enabled` "
            "to extract the `Status` custom field gid and enabled options.\n"
            if proj_gids else ""
        )
        + "Reply with ONLY a single JSON object (no markdown fences): "
        '{"asana_user_gid": "...", "workspace_gid": "...", "slack_user_id": "...", '
        '"status_field": {"gid": "...", "options": {"Name": {"gid": "...", "color": "..."}}}}'
    )
    cmd = [
        kind.binary, "--print", "--model", settings.model_id("haiku"),
        "--tools", "ToolSearch",
        "--allowedTools", "mcp__asana__get_me",
        "--allowedTools", "mcp__asana__search_tasks",
        "--allowedTools", "mcp__asana__get_task",
        "--allowedTools", "mcp__slack__slack_search_users",
        "--disallowedTools", "mcp__dandori__*",
        "--setting-sources", "user",
        "--settings", json.dumps({
            "apiKeyHelper": "printenv ANTHROPIC_API_KEY",
            "env": {"CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "0"},
        }),
    ]
    try:
        ran = subprocess.run(
            cmd, input=prompt, capture_output=True, text=True,
            cwd="/tmp", env=kind.env(), timeout=120, check=False,
        )
    except subprocess.TimeoutExpired:
        set_work("failed", "discover", "Lookup timed out after 2 minutes.")
        return
    raw = (ran.stdout or "").strip()
    m = re.search(r"\{[\s\S]*\}", raw)
    if not m:
        set_work("failed", "discover", "Could not read IDs from Asana/Slack. Check step 3 is connected.")
        return
    try:
        found = json.loads(m.group(0))
    except ValueError:
        set_work("failed", "discover", "Received unreadable JSON from lookup.")
        return
    updated: list[str] = []
    if str(found.get("asana_user_gid") or "").isdigit():
        put(cfg, "owner.asana_user_gid", str(found["asana_user_gid"]))
        updated.append("Asana user ID")
    if str(found.get("workspace_gid") or "").isdigit():
        put(cfg, "asana.workspace_gid", str(found["workspace_gid"]))
        updated.append("Asana workspace ID")
    if str(found.get("slack_user_id") or "").startswith("U"):
        put(cfg, "owner.slack_user_id", str(found["slack_user_id"]))
        updated.append("Slack member ID")
    sf = found.get("status_field")
    if isinstance(sf, dict) and str(sf.get("gid") or "").isdigit() and isinstance(sf.get("options"), dict) and sf["options"]:
        existing_sf = get(cfg, "asana.status_field") or {}
        by_stage = existing_sf.get("by_stage") if isinstance(existing_sf, dict) else {}
        put(cfg, "asana.status_field", {"gid": str(sf["gid"]), "options": sf["options"], "by_stage": by_stage or {}})
        updated.append(f"Status colours ({len(sf['options'])} options)")
    if updated:
        setup.save(cfg)
        note("Saved to config.json: " + ", ".join(updated))
        set_work("done", "discover", "Auto-filled: " + ", ".join(updated) + ".")
    else:
        set_work("done", "discover", "No new IDs needed filling.")
    recheck()


ACTIONS = {
    "recheck": "Check again",
    "install_claude": "Install Claude Code",
    "gateway": "Connect the model gateway",
    "connect": "Connect Asana, Slack, Google and Notion",
    "discover": "Auto-fill Asana & Slack IDs",
    "interview": "The profile interview",
    "install_app": "Install the app",
    "restart": "Restart the page",
}


def run(action: str) -> tuple[int, dict]:
    if action not in ACTIONS:
        return 400, {"error": f"no such step: {action}"}
    if action == "recheck":
        recheck()
        return 202, {"state": "checking"}
    with work_lock:
        if work["state"] == "running" and work["action"] in ("install_claude", "connect", "discover", "gateway_direct"):
            return 409, {"error": "Another setup step is still running."}
    zsh_bin = shutil.which("zsh") or "/bin/zsh"
    if action == "install_claude":
        install_cmd = (
            'tmp="$(mktemp "${TMPDIR:-/tmp}/claude-install.XXXXXX")" && '
            'trap \'rm -f "$tmp"\' EXIT INT TERM && '
            'chmod 600 "$tmp" && '
            'curl --proto "=https" --tlsv1.2 -fsSL -o "$tmp" https://claude.ai/install.sh && '
            'bash "$tmp"'
        )
        target = lambda: _stream(  # noqa: E731
            action, ["/bin/bash", "-c", install_cmd],
            "Installing Claude Code. About a minute.", "Claude Code is installed.")
    elif action == "connect":
        target = lambda: _stream(  # noqa: E731
            action, [zsh_bin, str(settings.SCRIPTS / "setup-mcp.sh")],
            "Adding the connections.", "Connections done. Checking them now.",
            use_pty=True)
    elif action == "discover":
        target = _discover_ids
    elif action == "gateway":
        target = lambda: _terminal(  # noqa: E731
            action, "Connecting Claude Code to Kraken's model gateway", GATEWAY,
            "Terminal is open. Answer its questions, then press Check again here.")
    elif action == "interview":
        target = lambda: _terminal(  # noqa: E731
            action, "Your DANDORI profile", INTERVIEW,
            "The interview is open in Terminal. Press Check again when it is done.")
    elif action == "install_app":
        target = lambda: _detached(  # noqa: E731
            action, [zsh_bin, str(ROOT / "install.sh")],
            "Installing. The page restarts itself; this window reconnects.")
    else:
        # Only this checkout's own launchd job is restarted, rewritten for the
        # new port and timezone. A server started some other way is left alone:
        # killing by pattern would also stop any other DANDORI on this Mac.
        if not ours("serve"):
            set_work("done", action, "Saved. Restart the page to use the new region, "
                                     "port or timezone: Install the app does it.")
            return 200, {"state": "done"}
        target = lambda: _detached(  # noqa: E731
            action, [shutil.which("python3") or "/usr/bin/python3",
                     str(settings.CORE / "launchd.py"), "on", "serve"],
            "Restarting the page with your new settings.")
    threading.Thread(target=target, daemon=True).start()
    return 202, {"state": "running"}


# ---------------------------------------------------------------- the answers

# Every plain field on the form: its key in config.json, how it is checked, and
# whether it is needed. The form posts them flat ("owner.name") and they are put
# back in place here, so the page and ./setup.py write the same file.
FIELDS = (
    ("owner.name", "text", True), ("owner.email", "text", True),
    ("owner.role", "text", False), ("owner.workstream", "text", False),
    ("owner.asana_user_gid", "digits", False), ("owner.slack_user_id", "text", False),
    ("client.name", "text", True), ("client.short", "short", True),
    ("client.domains", "list", False), ("client.language", "text", True),
    ("client.support_url", "url", False),
    ("timezone", "tz", True), ("models.region", "region", True),
    ("asana.workspace_gid", "digits", False),
    ("meeting.name", "text", True), ("meeting.time_local", "hhmm", True),
    ("meeting.minutes", "minutes", True), ("meeting.days", "days", True),
    ("meeting.notes_title", "text", False),
    ("slack.channel_hints", "list", False),
    ("desk.name", "text", True), ("desk.command", "command", True),
    ("desk.port", "port", True), ("desk.morning_sweep", "hhmm", False),
    ("desk.auto_sweep_minutes", "auto_mins", False),
)
LANGUAGE_FIELDS = (("language.level", "text", False), ("language.register", "text", False),
                   ("language.readings", "bool", False))
DATABASE_FIELDS = (("database.mcp", "text", True), ("database.command", "text", False),
                   ("database.conn", "text", False))
ROUND_FIELDS = (
    ("prioritization.who", "text", True), ("prioritization.slack_user_id", "text", False),
    ("prioritization.channel", "text", False), ("prioritization.channel_id", "text", False),
    ("prioritization.anchor", "date", True), ("prioritization.every_days", "every_days", True),
    ("prioritization.thread_at", "hhmm", False),
    ("prioritization.ce_projects", "gids", False), ("prioritization.cdl_owner_field", "digits", False),
)
# Only the port requires rebinding the listening socket. Region, database MCP
# and timezone are read dynamically on each call.
RESTART_KEYS = ("desk.port",)


def get(cfg: dict, path: str):
    node = cfg
    for part in path.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return node


def put(cfg: dict, path: str, value) -> None:
    *parents, last = path.split(".")
    node = cfg
    for part in parents:
        node = node.setdefault(part, {})
    node[last] = value


def _clean(kind: str, raw):
    """(value, why it is wrong or "")."""
    if kind == "bool":
        return bool(raw), ""
    if kind in ("list", "days", "gids"):
        items = raw if isinstance(raw, list) else re.split(r"[,\n]+", str(raw or ""))
        items = [str(x).strip() for x in items if str(x).strip()]
        if kind == "days":
            items = [d[:3].title() for d in items]
            bad = setup.days(" ".join(items))
            return items, bad or ("Pick at least one day." if not items else "")
        if kind == "gids":
            gids = [setup.gid_from(x) for x in items if setup.gid_from(x)]
            bad_gids = [g for g in gids if not g.isdigit()]
            return gids, (f"No Asana id in {bad_gids[0][:40]}." if bad_gids else "")
        return items, ""
    text = str(raw if raw is not None else "").strip()
    int_ranges = {
        "int": (0, 10**9, "A whole number."),
        "port": (1024, 65535, "A port between 1024 and 65535."),
        "minutes": (1, 1440, "Minutes between 1 and 1440."),
        "auto_mins": (0, 1440, "Minutes between 0 and 1440."),
        "every_days": (1, 365, "Days between 1 and 365."),
    }
    if kind in int_ranges:
        lo, hi, msg = int_ranges[kind]
        if not text.isdigit():
            return text, msg
        val = int(text)
        return (val, "") if lo <= val <= hi else (text, msg)
    if not text:
        return "", ""
    why = {
        "digits": setup.digits, "hhmm": setup.hhmm, "tz": setup.tzcheck,
        "short": setup.short_check, "url": setup.url_opt,
        "region": lambda r: "" if r in setup.REGIONS else "One of eu, us, apac.",
        "command": lambda c: "" if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", c) else
                   "Letters, digits and dashes.",
        "date": lambda d: "" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) else "As YYYY-MM-DD.",
    }.get(kind, lambda _: "")(text)
    return text, why


def save_answers(form: dict) -> tuple[int, dict]:
    """Merge what the form posted into config.json, keeping every other key.

    Nothing is written while any answer is wrong, so a half-saved config never
    reaches a sweep. Returns the field errors for the page to mark.
    """
    cfg = setup.load()
    before = {k: get(cfg, k) for k in RESTART_KEYS}
    errors: dict[str, str] = {}

    def take(fields) -> None:
        for path, kind, needed in fields:
            if path not in form:
                continue
            value, why = _clean(kind, form[path])
            if not why and needed and value in ("", [], None):
                why = "This one is needed."
            if why:
                errors[path] = why
            else:
                put(cfg, path, value)

    take(FIELDS)

    projects = []
    for row in form.get("asana.projects") or []:
        gid = setup.gid_from(str(row.get("url") or ""))
        if gid:
            if not gid.isdigit():
                errors["asana.projects"] = f"No project number in {gid[:60]}."
                continue
            projects.append({"gid": gid, "name": str(row.get("name") or "").strip()})
    put(cfg, "asana.projects", projects)
    cfg["asana"].setdefault("exclude_projects", [])

    rooms = []
    for row in form.get("meeting.also") or []:
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        at, why = _clean("hhmm", row.get("time_local") or "")
        on, why2 = _clean("days", row.get("days") or [])
        if why or why2 or not at:
            errors["meeting.also"] = f"{name}: {why or why2 or 'needs a start time.'}"
            continue
        kind = str(row.get("kind") or "weekly")
        prev = next((r for r in get(cfg, "meeting.also") or [] if r.get("name") == name), {})
        old = {k: v for k, v in prev.items() if k not in ("kind", "record")}
        room = {"name": name, "time_local": at, "days": on}
        if kind != "other":
            room["kind"] = kind
        if kind in ("weekly", "huddle"):
            room["record"] = prev.get("record", "")
        # Keys the page does not show (tab, what, record) survive a save.
        rooms.append({**old, **room})
    put(cfg, "meeting.also", rooms)

    lang = cfg.setdefault("language", {})
    lang["client"] = get(cfg, "client.language") or "en"
    if lang["client"] != "en":
        take(LANGUAGE_FIELDS)
        lang.setdefault("reading_terms", [])
        lang.setdefault("plain_runs", [])

    if form.get("database.on"):
        take(DATABASE_FIELDS)
    elif "database.on" in form:
        cfg["database"] = {"mcp": "", "command": "", "conn": ""}

    if form.get("prioritization.on"):
        take(ROUND_FIELDS)
        p = cfg["prioritization"]
        for key in ("ce_projects", "moved", "holidays"):
            p.setdefault(key, [])
        p.setdefault("cdl_owner_field", "")
    elif "prioritization.on" in form:
        cfg.pop("prioritization", None)

    if errors:
        return 400, {"errors": errors}

    cfg.setdefault("slack", {}).setdefault("search_scope", "all")
    for job in ("ask", "refresh", "prep"):
        cfg.setdefault(job, {"effort": "medium"})
    cfg.setdefault("post", {})
    cfg.setdefault("calendar", {"work_words": []})
    cfg.setdefault("_readme", "Your answers to the setup questions. "
                              "Every key is explained in core/setup/QUESTIONS.md.")
    if setup.CONFIG.exists():
        bak = setup.CONFIG.with_suffix(".json.bak")
        shutil.copy(setup.CONFIG, bak)
        _chmod_private(bak)
    try:
        setup.save(cfg)
    except (ValueError, FileExistsError) as exc:
        return 409, {"errors": {"client.short": str(exc)}}
    with contextlib.redirect_stdout(io.StringIO()):
        setup.profile(cfg)
    tz_val = str(get(cfg, "timezone") or "").strip()
    if tz_val:
        os.environ["TZ"] = tz_val
        if hasattr(time, "tzset"):
            time.tzset()
    db_mcp = str(get(cfg, "database.mcp") or "").strip()
    db_cmd = str(get(cfg, "database.command") or "").strip()
    db_conn = str(get(cfg, "database.conn") or "").strip()
    if db_mcp and db_cmd:
        cmd_path = Path(db_cmd).expanduser()
        if cmd_path.exists() and shutil.which("claude"):
            try:
                cjson = json.loads((Path.home() / ".claude.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                cjson = {}
            if db_mcp not in (cjson.get("mcpServers") or {}):
                args = ["claude", "mcp", "add", "--scope", "user", "-e", "PGSSLMODE=require"]
                if db_conn:
                    args += ["-e", f"KTDB_CONN={db_conn}"]
                args += [db_mcp, "--", str(cmd_path)]
                subprocess.run(args, capture_output=True, text=True, timeout=15)
                recheck()
    # The standup fold-in runs as the meeting ends, so it follows the answers,
    # but only for an agent this checkout already owns. Another copy of DANDORI
    # on the same Mac (a test clone, an old checkout) must never take over the
    # agents of the one that is installed; `./install.sh` is what claims them.
    if ours("post") or ours("serve"):
        try:
            launchd.on("post")
        except (OSError, subprocess.SubprocessError):
            pass
    if ours("doctor") or ours("serve"):
        try:
            launchd.on("doctor")
        except (OSError, subprocess.SubprocessError):
            pass
    if ours("brief"):
        try:
            launchd.on("brief")
        except (OSError, subprocess.SubprocessError):
            pass
    if ours("serve"):
        try:
            import plistlib

            with launchd.plist_path("serve").open("wb") as fh:
                plistlib.dump(launchd.build("serve"), fh)
        except OSError:
            pass
        cmd = str(get(cfg, "desk.command") or "").strip()
        if cmd and "/" not in cmd:
            bin_dir = Path.home() / ".local" / "bin"
            try:
                bin_dir.mkdir(parents=True, exist_ok=True)
                target = bin_dir / cmd
                target.unlink(missing_ok=True)
                target.symlink_to(ROOT / "bin" / "DANDORI")
            except OSError:
                pass
    restart = any(get(cfg, k) != v for k, v in before.items())
    return 200, {"saved": True, "restart": restart,
                 "port": get(cfg, "desk.port") or settings.port()}
