#!/usr/bin/env python3
"""Whose desk this is: the one place that reads the active client workspace in `clients/`.

DANDORI separates its universal engine (`core/`) from each client workspace
(`clients/<client>/`, such as `clients/ee/`). Every CDL runs the same `core/`,
while everything specific to their client and workflow lives in `clients/<client>/`:

    clients/<client>/
        config.json     machine-readable settings (IDs, rooms, timezone, models)
        profile.md      the owner's playbook in prose (house style, people, rules)
        plugin.py       optional client plugin hooks (audit rules, account regex, etc.)
        scripts/        client-specific workflow scripts and tools
        docs/           client working documents, handovers, sheets and PDFs
        state/          board.json, asks.json, calendar.json, prefs.json, history/
        output/         rendered desk.html and desk.md
        logs/           run logs
        tmp/            scratch space for patches and data dumps

Everything in `core/` asks this module for paths and settings rather than
hard-coding them, so a missing or half-written file falls back to neutral
defaults and the setup page still draws on a fresh Mac.

    python3 core/settings.py          what the desk knows about your workspace
    python3 core/settings.py --prompt core/prompts/refresh.md
                                      the prompt exactly as a headless run gets it
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
import os
import re
import tempfile
import sys
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path

import io_util

# A packaged desktop install has immutable resources and a private writable
# app-data directory. Set by packaging/desktop.py before importing the engine.
CORE = Path(sys._MEIPASS) / "core" if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
REPO = CORE.parent
ROOT = REPO
CLIENTS = Path(getattr(sys, "_dandori_home", REPO)) / "clients"
PACKAGING = REPO / "packaging"
PROMPTS = CORE / "prompts"
STATIC = CORE / "static"
SETUP_DIR = CORE / "setup"
SCRIPTS = CORE / "scripts"

VERSION = "2.0.6"
VERSION_NAME = "Daruma"
WORKSPACE_UI = True

_cache: dict = {"stamp": None, "data": {}}
_prefs_cache: io_util.CachedJson | None = None
_claude_settings_cache: io_util.CachedJson | None = None


_CLIENT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def _safe_client_dir(slug: str) -> Path | None:
    s = str(slug or "").strip().lower()
    if not s or s in (".", "..") or not _CLIENT_SLUG_RE.fullmatch(s):
        return None
    try:
        cand = (CLIENTS / s).resolve()
        if cand.parent == CLIENTS.resolve():
            return cand
    except OSError:
        return None
    return None


def resolve_client_dir() -> Path:
    """Find the active client directory in `clients/<slug>/`."""
    override = os.environ.get("DANDORI_CLIENT", "").strip().lower()
    if override:
        safe = _safe_client_dir(override)
        if safe is not None:
            return safe
    active = CLIENTS / "active"
    if active.is_symlink():
        try:
            target = (CLIENTS / os.readlink(active)).resolve()
            if target.parent == CLIENTS.resolve():
                return target
        except OSError:
            pass
    elif active.is_file():
        try:
            slug = active.read_text(encoding="utf-8").strip().lower()
            safe = _safe_client_dir(slug)
            if safe is not None:
                return safe
        except OSError:
            pass
    found = sorted(
        p.parent
        for p in CLIENTS.glob("*/config.json")
        if p.parent.name not in ("active", "default")
    )
    if found:
        return found[0]
    if (CLIENTS / "default" / "config.json").exists():
        return CLIENTS / "default"
    if (REPO / "config.json").exists():
        return REPO
    return CLIENTS / "default"


CLIENT_DIR = resolve_client_dir()
CONFIG = CLIENT_DIR / "config.json"
PROFILE = (REPO / "me" / "profile.md") if CLIENT_DIR == REPO else (CLIENT_DIR / "profile.md")
STATE_DIR = CLIENT_DIR / "state"
OUTPUT_DIR = CLIENT_DIR / "output"
DOCS_DIR = CLIENT_DIR / "docs"
LOGS_DIR = CLIENT_DIR / "logs"
TMP_DIR = CLIENT_DIR / "tmp"
CLIENT_SCRIPTS_DIR = CLIENT_DIR / "scripts"
PLUGIN_FILE = CLIENT_DIR / "plugin.py"


def _set_active_marker(slug: str) -> None:
    """Replace the selector atomically. Windows does not require symlink rights."""
    active = CLIENTS / "active"
    if os.name != "nt":
        with tempfile.TemporaryDirectory(prefix=".selector-", dir=CLIENTS) as tmp:
            link = Path(tmp) / "active"
            try:
                link.symlink_to(slug, target_is_directory=True)
            except OSError:
                pass
            else:
                link.replace(active)
                return
    io_util.atomic_write_text(active, slug + "\n")


def _select_directory(slug: str, initial: bool) -> Path:
    clean = slug.strip().lower()
    if clean == "active" or not _CLIENT_SLUG_RE.fullmatch(clean):
        raise ValueError("Invalid workspace name.")
    CLIENTS.mkdir(parents=True, exist_ok=True)
    target = CLIENTS / clean
    default = CLIENTS / "default"
    if target.is_symlink() or _safe_client_dir(clean) != target.absolute().resolve():
        raise ValueError("Choose a local workspace directory.")
    moved = False
    if initial and CLIENT_DIR == default and default != target:
        # A running SQLite workspace and its OS credential namespace must
        # never move. The short name is presentation data in this case.
        if target.exists():
            raise FileExistsError("This workspace already exists. Select it explicitly or choose another name.")
        if (default / "state" / "workspace.sqlite3").exists():
            target = default
        elif default.exists():
            if default.is_symlink():
                raise ValueError("Invalid default workspace directory.")
            default.rename(target)
            moved = True
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        _set_active_marker(target.name)
    except OSError:
        if moved:
            target.rename(default)
        raise
    return target


def activate_client(slug: str, *, initial: bool = False) -> Path:
    """Activate an independent workspace. Only first setup can rename a blank default."""
    global CLIENT_DIR, CONFIG, PROFILE, STATE_DIR, OUTPUT_DIR, DOCS_DIR, LOGS_DIR, TMP_DIR, CLIENT_SCRIPTS_DIR, PLUGIN_FILE, _prefs_cache
    target = _select_directory(slug, initial)
    CLIENT_DIR = target
    CONFIG = CLIENT_DIR / "config.json"
    PROFILE = CLIENT_DIR / "profile.md"
    STATE_DIR = CLIENT_DIR / "state"
    OUTPUT_DIR = CLIENT_DIR / "output"
    DOCS_DIR = CLIENT_DIR / "docs"
    LOGS_DIR = CLIENT_DIR / "logs"
    TMP_DIR = CLIENT_DIR / "tmp"
    CLIENT_SCRIPTS_DIR = CLIENT_DIR / "scripts"
    PLUGIN_FILE = CLIENT_DIR / "plugin.py"
    _cache.update(stamp=None, data={})
    _prefs_cache = None
    main_mod = sys.modules.get("__main__")
    main_stem = Path(getattr(main_mod, "__file__", "") or "").stem if main_mod is not None else ""
    for mod_name, attrs in (
        ("board", {"BOARD": STATE_DIR / "board.json", "LOCKFILE": STATE_DIR / "board.lock"}),
        ("serve", {"BOARD": STATE_DIR / "board.json", "ASKS": STATE_DIR / "asks.json", "LOCK": STATE_DIR / "refresh.lock"}),
        ("serve_agent", {"BOARD": STATE_DIR / "board.json", "LOCK": STATE_DIR / "refresh.lock"}),
        ("serve_asks", {"BOARD": STATE_DIR / "board.json", "ASKS": STATE_DIR / "asks.json"}),
        ("serve_ai", {"BOARD": STATE_DIR / "board.json"}),
        ("setup", {"CONFIG": CONFIG, "PROFILE": PROFILE}),
        ("setup_page", {"BOARD": STATE_DIR / "board.json", "LOG": LOGS_DIR / "setup.log"}),
        ("keep", {"BOARD": STATE_DIR / "board.json", "HISTORY": STATE_DIR / "history"}),
        ("calendar_sync", {"STORE": STATE_DIR / "calendar.json", "SEEN": STATE_DIR / "calendar-seen.json", "LOCK": STATE_DIR / "calendar.lock"}),
        ("scout", {"SEEN": STATE_DIR / "scout-seen.json", "DELTA": TMP_DIR / "delta.json", "LOCK": STATE_DIR / "scout.lock", "LOG": LOGS_DIR / "scout.log"}),
        ("notify", {"_activity": io_util.CachedJson(STATE_DIR / "sync-activity.json"), "SEEN_FILE": STATE_DIR / "notify-seen.json", "REFRESH_LOCK": STATE_DIR / "refresh.lock"}),
        ("render", {"PREFS": STATE_DIR / "prefs.json"}),
        ("make_doc", {"DOCS": DOCS_DIR}),
        ("compact", {"LOG": LOGS_DIR / "compact.log"}),
    ):
        mods = []
        mod = sys.modules.get(mod_name)
        if mod is not None:
            mods.append(mod)
        if main_mod is not None and main_stem == mod_name and main_mod is not mod:
            mods.append(main_mod)
        for target_mod in mods:
            for attr, val in attrs.items():
                setattr(target_mod, attr, val)
    return target


def client_rel(path: Path) -> str:
    """A path relative to the repo root, for readable messages and prompts."""
    try:
        return str(path.relative_to(REPO))
    except ValueError:
        return str(path)


_render_session = ContextVar("dandori_render_session", default=None)


@contextmanager
def render_session():
    """One consistent config per render, isolated from setup and other threads."""
    token = _render_session.set({})
    try:
        yield
    finally:
        _render_session.reset(token)


def conf() -> dict:
    session = _render_session.get()
    if session is None:
        return _read_config()
    if session.get("path") != CONFIG:
        session.clear()
        session.update(path=CONFIG, config=_read_config())
    return session["config"]


def render_memo(name: str) -> dict | None:
    """Private to a single render. Never keep client strings across renders."""
    session = _render_session.get()
    if session is None:
        return None
    if session.get("path") != CONFIG:
        conf()
    return session.setdefault(name, {})


def _read_config() -> dict:
    """config.json as a dict, re-read only when the file changes.

    The server lives for weeks and the setup is edited while it runs, so a
    module-level read at import would serve last month's answers.
    """
    try:
        st = CONFIG.stat()
        stamp = (str(CONFIG), st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    if _cache["stamp"] != stamp:
        try:
            data = json.loads(CONFIG.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        _cache.update(stamp=stamp, data=data if isinstance(data, dict) else {})
    return _cache["data"]


def section(name: str) -> dict:
    value = conf().get(name)
    return value if isinstance(value, dict) else {}


def env(name: str, default: str = "") -> str:
    """An override from the environment: DANDORI_<name>."""
    return os.environ.get(f"DANDORI_{name}") or default


# ---------------------------------------------------------------- who and whom

def owner_name() -> str:
    return str(section("owner").get("name") or "")


def first_name() -> str:
    return owner_name().split(" ")[0] if owner_name() else ""


def owner_email() -> str:
    return str(section("owner").get("email") or "").lower()


def workstream() -> str:
    return str(section("owner").get("workstream") or "")


def owner_aliases() -> set[str]:
    """Every way a board string can name the owner: "you", "me", the full name, the first."""
    names = {"you", "me"}
    if owner_name():
        names |= {owner_name().lower(), first_name().lower()}
    return names


def client_name() -> str:
    return str(section("client").get("name") or "the client")


def client_short() -> str:
    """The short name the page puts on its tabs: "EE my work", "EE what I say"."""
    c = section("client")
    return str(c.get("short") or c.get("name") or "Client")


def client_code() -> str:
    """The lowercase folder slug for the client (`ee`, `acme`)."""
    if CLIENT_DIR != REPO and CLIENT_DIR.name != "default":
        return CLIENT_DIR.name
    return client_short().lower()


def client_domains() -> tuple[str, ...]:
    return tuple(str(d).lower().lstrip("@") for d in section("client").get("domains") or [] if d)


def is_client(text: str) -> bool:
    """Whether a holder or a speaker string names the client, not Kraken."""
    t = (text or "").strip().lower()
    names = {client_short().lower(), client_name().lower(), "client"}
    return any(t == n or t.startswith(n + " ") or t.startswith(n + ",") for n in names if n)


def desk_name() -> str:
    return str(section("desk").get("name") or "DANDORI")


def version() -> str:
    return VERSION


def version_name() -> str:
    return VERSION_NAME


def version_label() -> str:
    """The release number and its name: `1.1.0 (Kinkaku)`."""
    return f"{VERSION} ({VERSION_NAME})" if VERSION_NAME else VERSION


def command() -> str:
    """What the owner types in a terminal: `DANDORI 4`, or whatever they chose."""
    return str(section("desk").get("command") or "DANDORI")


def port() -> int:
    try:
        return int(os.environ.get("DANDORI_PORT")
                   or section("desk").get("port") or 8787)
    except ValueError:
        return 8787


# ---------------------------------------------------------------- time

def hook_command(name: str) -> str:
    """Keep guard hooks active even without an installed Python interpreter."""
    import shlex
    if getattr(sys, "frozen", False):
        return shlex.join([sys.executable, "--worker", name])
    return shlex.join(["python3", str(CORE / (name + ".py"))])


def agent_directory() -> Path:
    """Use the current client folder when the application bundle is read-only."""
    return CLIENT_DIR if getattr(sys, "frozen", False) else REPO


def worker_prompt(text: str) -> str:
    """Use the executable's fixed helper list in packaged agent instructions."""
    if not getattr(sys, "frozen", False):
        return text
    return re.sub(r"(?<![\w/])(?:\./core/(apply|tick|digest|audit|scout|check)\.py|python3 core/(make_doc)\.py)\b",
                  lambda match: hook_command(match[1] or match[2]), text)


def format_day(day: date, pattern: str) -> str:
    """Unpadded day numbers without a platform-specific strftime flag."""
    # Aware datetimes representing the same instant can have different local
    # dates. Cache only plain calendar dates.
    memo = render_memo("dates") if type(day) is date else None
    if memo is None:
        return day.strftime(pattern.replace("%-d", str(day.day)))
    key = (day, pattern)
    if key not in memo:
        memo[key] = day.strftime(pattern.replace("%-d", str(day.day)))
    return memo[key]


def tz_name() -> str:
    return str(conf().get("timezone") or section("meeting").get("timezone") or "")


def tz() -> tzinfo:
    """The owner's working timezone, or this machine's when none is set."""
    name = tz_name()
    if name:
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(name)
        except Exception:
            pass
    return datetime.now().astimezone().tzinfo or timezone.utc


def now() -> datetime:
    return datetime.now(tz())


def today() -> date:
    return now().date()


def offset(day: date | None = None) -> str:
    """The UTC offset on a day as +09:00, for a time written into a query."""
    day = day or today()
    stamp = datetime(day.year, day.month, day.day, 12, tzinfo=tz()).strftime("%z")
    return f"{stamp[:3]}:{stamp[3:]}" if stamp else "+00:00"


# ---------------------------------------------------------------- the rooms

DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def meeting() -> dict:
    """The main standup: name, time, length and days, with defaults filled in."""
    m = dict(section("meeting"))
    m.setdefault("name", "Standup")
    m.setdefault("time_local", "10:30")
    m.setdefault("minutes", 30)
    m["days"] = [d for d in m.get("days") or ["Mon", "Wed"] if d in DAYS]
    return m


def meeting_ends() -> tuple[int, int]:
    """When the main standup finishes, as (hour, minute): the fold-in starts then."""
    m = meeting()
    try:
        h, mi = (int(x) for x in str(m["time_local"]).split(":")[:2])
    except ValueError:
        h, mi = 10, 30
    end = datetime(2000, 1, 1, h, mi) + timedelta(minutes=int(m.get("minutes") or 30))
    return end.hour, end.minute


def notes_title() -> str:
    m = meeting()
    return str(m.get("notes_title") or m.get("name") or "")


def morning_sweep() -> str:
    """When the morning refresh runs on a working day, as HH:MM, or "" for never."""
    value = section("desk").get("morning_sweep", "08:15")
    return str(value or "")


def _prefs() -> dict:
    global _prefs_cache
    target = STATE_DIR / "prefs.json"
    if _prefs_cache is None or _prefs_cache.path != target:
        _prefs_cache = io_util.CachedJson(target)
    data = _prefs_cache.load({}, copy_value=False)
    return data if isinstance(data, dict) else {}


def invalidate_prefs_cache() -> None:
    if _prefs_cache is not None:
        _prefs_cache.invalidate()


def _claude_settings() -> dict:
    global _claude_settings_cache
    target = Path.home() / ".claude" / "settings.json"
    if _claude_settings_cache is None or _claude_settings_cache.path != target:
        _claude_settings_cache = io_util.CachedJson(target)
    data = _claude_settings_cache.load({}, copy_value=False)
    return data if isinstance(data, dict) else {}


def sync_alerts() -> bool:
    return _prefs().get("desk-sync-alerts", "on") != "off"


def auto_sweep_mins() -> int:
    """Minutes between background delta scouts on working days, or 0 when off.

    Settings on the page writes `desk-auto` into `state/prefs.json` ("15", "30",
    or "off"), overriding `config.json` `desk.auto_sweep_minutes` (default 15).
    `DANDORI_AUTO_SWEEP` overrides both for testing or a single session.
    """
    raw = env("AUTO_SWEEP")
    if not raw:
        raw = str(_prefs().get("desk-auto") or "").strip()
    if not raw:
        val = section("desk").get("auto_sweep_minutes", 15)
        raw = str(val if val is not None else 15).strip()
    if raw.lower() in ("0", "off", "false", "none", "manual"):
        return 0
    try:
        mins = int(raw)
    except ValueError:
        return 15
    return max(5, mins) if mins > 0 else 0


def prioritization() -> dict:
    """The optional build-order round. Empty when the owner has none: skip it all."""
    p = section("prioritization")
    return p if p.get("anchor") or p.get("channel") or p.get("who") else {}


def language() -> dict:
    lang = dict(section("language"))
    lang.setdefault("client", section("client").get("language") or "en")
    return lang


def readings() -> bool:
    """Whether client-language lines carry {word|reading} markup the page draws as ruby."""
    return bool(language().get("readings"))


def work_words() -> tuple[str, ...]:
    """Words that make a calendar meeting work rather than personal."""
    words = [workstream(), client_short(), client_name()] + list(section("calendar").get("work_words") or [])
    return tuple(w for w in (str(x).strip() for x in words) if w and w.lower() not in ("client", "the client"))


# ---------------------------------------------------------------- tools

def database_mcp() -> str:
    """The MCP server for a read-only production replica, or "" for none."""
    return str(section("database").get("mcp") or "")


def asana_status_field() -> dict:
    """The client project's Status field: its gid and its options.

    `{"gid": "...", "options": {"<name>": {"gid": "...", "color": "orange"}}}`,
    from `config.json` `asana.status_field`. With it the page draws each Status
    in the colour Asana gives it and can set one when the owner presses the
    button; without it the desk still says which tickets are behind, in plain
    chips, and the owner changes them by hand.
    """
    raw = section("asana").get("status_field")
    if not isinstance(raw, dict):
        return {}
    opts = raw.get("options") if isinstance(raw.get("options"), dict) else {}
    return {
        "gid": str(raw.get("gid") or ""),
        "options": {str(k): v for k, v in opts.items() if isinstance(v, dict)},
    }


def asana_status_by_stage() -> dict[str, str]:
    """The client Status a CE build's stage means, `{stage: option}`.

    From `config.json` `asana.status_field.by_stage`, e.g. an engineer building
    it means the client ticket should read "in development". Only stages from
    `internal_ticket.build.stage` and only options the field actually has, so a
    typo is dropped here rather than drawn as a Status Asana cannot take. Empty
    when unset, and then the desk only says a Status is behind when a sweep
    found an event that moved it.
    """
    raw = (section("asana").get("status_field") or {})
    raw = raw.get("by_stage") if isinstance(raw, dict) else None
    opts = asana_status_field().get("options", {})
    stages = ("refining", "queued", "building", "review", "released", "verified")
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if k in stages and str(v) in opts}


def asana_status_rank(name: str) -> int:
    """Where one Status sits in the field's own order, or -1 when it is not one."""
    names = list(asana_status_field().get("options", {}))
    return names.index(str(name or "")) if str(name or "") in names else -1


def asana_status_color(name: str) -> str:
    """Asana's colour name for one Status option, or "" when it is not known."""
    opt = asana_status_field().get("options", {}).get(str(name or "")) or {}
    return re.sub(r"[^a-z-]", "", str(opt.get("color") or "").lower())


def auto_asana_status() -> bool:
    """Whether DANDORI automatically updates the Asana Status custom field on
    incomplete tickets assigned to the owner when `status_should` or `by_stage`
    advances. Defaults to True when `asana.status_field` is configured."""
    if not asana_status_field().get("gid"):
        return False
    raw = env("AUTO_ASANA_STATUS")
    if not raw:
        raw = str(_prefs().get("desk-auto-status") or "").strip()
    if not raw:
        val = section("asana").get("auto_status")
        if val is not None:
            return bool(val)
        return True
    return raw.lower() not in ("0", "off", "false", "no", "manual")


REGIONS = ("eu", "us", "apac")


def _mac_tz() -> str:
    try:
        target = os.readlink("/etc/localtime")
        if "zoneinfo/" in target:
            return target.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return ""


def region() -> str:
    r = str(section("models").get("region") or "").lower()
    if r in REGIONS:
        return r
    claude_cfg = _claude_settings()
    model = str((claude_cfg.get("env") or {}).get("ANTHROPIC_DEFAULT_OPUS_MODEL") or "")
    for cand in REGIONS:
        if f"-{cand}-" in model:
            return cand
    zone = tz_name() or _mac_tz()
    if zone.startswith(("Asia/", "Australia/", "Pacific/")):
        return "apac"
    if zone.startswith("America/"):
        return "us"
    return "eu"


def model_id(family: str, version: str = "") -> str:
    """A LiteLLM model id on the Kraken gateway for this owner's region."""
    tail = f"-{version}" if version else ""
    return f"claude-low-carbon-{region()}-{family}{tail}"


# ---------------------------------------------------------------- prompts

PRIVATE_KEYS = ("ask", "refresh", "delta", "prep", "post", "models", "_readme")


def context() -> str:
    """The block every headless run reads before its prompt.

    Headless runs do not load AGENTS.md (an ask drops project settings on
    purpose, and a sweep should not depend on them), so who the work is for has
    to travel with the prompt. The prompts say the mechanics; this says whose.
    """
    cfg = {k: v for k, v in conf().items() if k not in PRIVATE_KEYS}
    try:
        profile = PROFILE.read_text(encoding="utf-8").strip()
    except OSError:
        profile = ""
    c_rel = client_rel(CLIENT_DIR)
    if not cfg and not profile:
        return (
            "# Who you are working for\n\n"
            "Nobody has run `./core/setup.py` on this desk yet, so there is no "
            f"`{c_rel}/config.json` and no `{c_rel}/profile.md`. Say so in your answer "
            "and do only what needs neither.\n\n---\n\n"
        )
    parts = [
        "# Who you are working for",
        "",
        f"Active client workspace: `{c_rel}/`",
        f"- Settings: `{client_rel(CONFIG)}`",
        f"- Profile: `{client_rel(PROFILE)}`",
        f"- Board state: `{client_rel(STATE_DIR / 'board.json')}`",
        f"- Rendered desk: `{client_rel(OUTPUT_DIR / 'desk.html')}` and `{client_rel(OUTPUT_DIR / 'desk.md')}`",
        f"- Client documents: `{client_rel(DOCS_DIR)}/`",
        f"- Client scripts: `{client_rel(CLIENT_SCRIPTS_DIR)}/`",
        f"- Scratch / patches: `{client_rel(TMP_DIR)}/`",
        "- Core tools: `./core/digest.py`, `./core/apply.py`, `./core/tick.py`, `./core/check.py`, `./core/audit.py`",
        "",
        "They name the owner, the client, the rooms, the people, the house style",
        "and the standing rules. Where they and the prompt below disagree about any",
        "of those, they win. The mechanics in the prompt do not change.",
        "",
        "```json",
        json.dumps(cfg, ensure_ascii=False, separators=(",", ":")),
        "```",
        "",
    ]
    if profile:
        parts += [f"## {client_rel(PROFILE)}", "", profile, ""]
    else:
        parts += [
            f"There is no `{client_rel(PROFILE)}` yet, so write plainly and ask the owner",
            "rather than guessing a house style.",
            "",
        ]
    return "\n".join(parts) + "\n---\n\n"


def resolve_prompt(path: Path | str) -> Path:
    """Resolve a prompt path against REPO or CORE."""
    p = Path(path)
    if p.is_absolute():
        return p
    if (REPO / p).exists():
        return REPO / p
    if (CORE / p).exists():
        return CORE / p
    if (PROMPTS / p.name).exists():
        return PROMPTS / p.name
    return REPO / p


def prompt(path: Path | str) -> str:
    """A prompt file as a headless run should receive it: whose, then what."""
    return context() + resolve_prompt(path).read_text(encoding="utf-8")


def client_cmd(args: list[str]) -> int:
    """List client workspaces in `clients/` or activate `clients/<slug>/`."""
    sub = (args[0] if args else "list").strip().lower()
    if sub in ("list", "-l", "--list", ""):
        folders = sorted(
            p for p in CLIENTS.iterdir()
            if p.is_dir() and p.name != "active" and not p.name.startswith(".")
        ) if CLIENTS.is_dir() else []
        if not folders:
            print("No client workspaces in clients/ yet. Run `DANDORI setup` to create one.")
            return 0
        print("Client workspaces in clients/:\n")
        for p in folders:
            mark = "*" if p.resolve() == CLIENT_DIR.resolve() else " "
            cfg_path = p / "config.json"
            info = "(not configured yet)"
            if cfg_path.exists():
                try:
                    c = json.loads(cfg_path.read_text(encoding="utf-8"))
                    cname = (c.get("client") or {}).get("name") or p.name.upper()
                    oname = (c.get("owner") or {}).get("name") or ""
                    ws = (c.get("owner") or {}).get("workstream") or ""
                    info = f"{cname}" + (f", {oname}" if oname else "") + (f" ({ws})" if ws else "")
                except (OSError, ValueError):
                    pass
            print(f" {mark} {p.name:<12} {info}")
        print(f"\nSwitch or create a workspace with: {command()} client <slug>")
        return 0
    target = activate_client(sub)
    if CONFIG.exists():
        return main([])
    print(f"Activated client workspace {client_rel(target)}/ (no config.json yet).")
    print(f"Run `{command()} setup` to configure this client workspace.")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "--prompt":
        sys.stdout.write(prompt(argv[1]))
        return 0
    if len(argv) >= 1 and argv[0] in ("--client", "client"):
        return client_cmd(argv[1:])
    if len(argv) >= 1 and argv[0] in ("--version", "-v"):
        print(f"{desk_name()} {version_label()}")
        return 0
    if not CONFIG.exists():
        print("No client config.json yet. Run ./core/setup.py or open `/setup` to answer the setup questions.")
        return 1
    m = meeting()
    scripts = sorted(CLIENT_SCRIPTS_DIR.glob("*.py")) if CLIENT_SCRIPTS_DIR.exists() else []
    print(f"{desk_name()} {version_label()} for {owner_name() or '(no name)'}, {workstream() or 'no workstream'}"
          f" with {client_name()} ({client_short()})")
    print(f"Client workspace: {client_rel(CLIENT_DIR)}/"
          + (f" (plugin: {client_rel(PLUGIN_FILE)}, {len(scripts)} scripts)" if PLUGIN_FILE.exists() else ""))
    print(f"Timezone {tz_name() or 'this machine'}, main room {m['name']}"
          f" {m['time_local']} {'/'.join(m['days'])}")
    print(f"Terminal command `{command()}`, page on port {port()}, models {region()}")
    print(f"Database MCP: {database_mcp() or 'none'}")
    print(f"Profile: {client_rel(PROFILE) if PROFILE.exists() else 'missing, run ./core/setup.py'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
