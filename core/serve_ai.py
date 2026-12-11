#!/usr/bin/env python3
"""External AI app launchers (Cursor / Grok Build, Claude Code, Claude Desktop).

Extracted from `core/serve.py`. `core/serve.py` re-exports all public symbols
from this module for backwards compatibility.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import quote, unquote

import handoff_hook
import ide
import io_util
import mcp_server
import render
import serve_asks
import settings

ROOT = settings.REPO
BOARD = settings.STATE_DIR / "board.json"
PENDING_HANDOFF = "ai-pending.json"
AI_TARGETS = ("cursor", "claude-code", "claude-desktop")


def _cursor_is_running() -> bool:
    """Check whether Cursor (Grok Build Desktop) is already running without
    spawning `bin/cursor`, which runs `open -n` and makes a duplicate Dock icon."""
    app = ide.info()
    lock_file = ide.data_dir(app["app"]) / "code.lock"
    if lock_file.exists():
        try:
            pid = int(lock_file.read_text(encoding="utf-8").strip())
            os.kill(pid, 0)
            return True
        except (OSError, ValueError):
            pass
    try:
        res = subprocess.run(
            ["pgrep", "-f", f"{Path(app['app'] or 'Cursor.app').name}/Contents/MacOS/{app['exe']}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=2,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _find_cursor_app() -> str:
    """Locate Cursor, or Grok Build Desktop as it is called since 30 Nov 2026."""
    return ide.find()


def _cursor_has_folder_open(folder: Path) -> bool:
    """True when a Cursor window has `folder` open as its workspace."""
    store = ide.data_dir() / "User/workspaceStorage"
    want = unquote(folder.resolve().as_uri()).rstrip("/")
    dbs = []
    try:
        for ws in store.glob("*/workspace.json"):
            try:
                uri = str(json.loads(ws.read_text(encoding="utf-8")).get("folder") or "")
            except (OSError, ValueError):
                continue
            if unquote(uri).rstrip("/") == want:
                dbs.append(str(ws.parent / "state.vscdb"))
    except OSError:
        return False
    if not dbs:
        return False
    try:
        res = subprocess.run(
            ["lsof", "-t", *dbs],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=3,
            check=False,
        )
        return bool(res.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def _cursor_open_folder(cursor_app: str, exe: str, folder: Path) -> None:
    """Open `folder` the way the app's own `cursor <folder>` command does."""
    contents = Path(cursor_app) / "Contents"
    electron, cli = contents / "MacOS" / exe, contents / "Resources/app/out/cli.js"
    if not (electron.is_file() and cli.is_file()):
        subprocess.run(["open", "-a", cursor_app, str(folder)], timeout=5, check=False)
        return
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("NODE_OPTIONS", "VSCODE_IPC_HOOK_CLI") and not k.startswith("ELECTRON_")
    }
    env["ELECTRON_RUN_AS_NODE"] = "1"
    try:
        subprocess.run(
            [str(electron), str(cli), str(folder)],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pass


def _cursor_focus_folder(cursor_app: str, folder: Path, exe: str = "Cursor") -> None:
    """Bring Cursor's chat on `folder` to the front, opening a window if needed."""
    was_running = _cursor_is_running()
    already = was_running and _cursor_has_folder_open(folder)
    _cursor_open_folder(cursor_app, exe, folder)
    if already:
        time.sleep(1.0)
        return
    deadline = time.time() + (15 if not was_running else 10)
    while time.time() < deadline:
        time.sleep(0.5)
        if _cursor_has_folder_open(folder):
            break
    time.sleep(1.5)


def _cursor_prompt_ok(text: str) -> bool:
    """Cursor refuses a `/prompt` link over 10,000 encoded characters or one
    that mentions a `.env` file."""
    return 21 + len(quote(text, safe="")) <= 10000 and not re.search(
        r"\.env(\b|\W)", text.lower()
    )


def _find_claude_app() -> str:
    """Locate Claude.app (Claude Desktop) on macOS."""
    for app in (Path("/Applications/Claude.app"), Path.home() / "Applications/Claude.app"):
        if app.exists():
            return str(app)
    return ""


def _claude_links_blocked() -> bool:
    """True when device management tells Claude.app to drop `claude://` links."""
    import plistlib

    user = os.environ.get("USER") or Path.home().name
    managed = Path("/Library/Managed Preferences")
    for plist in (
        managed / user / "com.anthropic.claudefordesktop.plist",
        managed / "com.anthropic.claudefordesktop.plist",
    ):
        try:
            value = plistlib.loads(plist.read_bytes()).get("disableDeepLinkRegistration")
        except (OSError, ValueError, AttributeError):
            continue
        if value is True or str(value).strip().lower() in ("true", "1", "yes"):
            return True
    return False


def _find_cli(name: str, *extra: Path) -> str:
    """A CLI on PATH, also where launchd's short PATH would not find it."""
    found = shutil.which(name)
    if found:
        return found
    for cand in (
        *extra,
        Path.home() / ".local/bin" / name,
        Path("/opt/homebrew/bin") / name,
        Path("/usr/local/bin") / name,
    ):
        if cand.exists():
            return str(cand)
    try:
        out = subprocess.run(
            ["/bin/zsh", "-lc", f"command -v {shlex.quote(name)}"],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    return out if out.startswith("/") else ""


def _find_claude_cli() -> str:
    return _find_cli("claude")


def _to_clipboard(text: str) -> bool:
    """Copy on the server side."""
    try:
        return (
            subprocess.run(
                ["pbcopy"], input=text.encode("utf-8"), timeout=5, check=False
            ).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


def _launch_in_terminal(tag: str, argv: list, prompt_text: str) -> None:
    """Start an attended agent in Terminal, in this folder, with `0o700` `.command` script."""
    io_util.ensure_private_dir(settings.TMP_DIR)
    p_file = settings.TMP_DIR / f"{tag}-launch-prompt.txt"
    io_util.atomic_write_text(p_file, prompt_text, mode=0o600)
    cmd_script = settings.TMP_DIR / f"launch-{tag}.command"
    io_util.atomic_write_text(
        cmd_script,
        "#!/bin/zsh\n"
        f"cd {shlex.quote(str(ROOT))} || exit 1\n"
        "export DANDORI_PROMPT_SENT=1\n"
        f"exec {' '.join(shlex.quote(str(a)) for a in argv)} \"$(cat {shlex.quote(str(p_file))})\"\n",
        mode=0o700,
    )
    subprocess.run(["open", str(cmd_script)], timeout=5, check=False)


def _set_pending_handoff(data: "dict | None") -> None:
    """Leave the prompt for the next Claude session started in this folder, or clear it."""
    path = settings.TMP_DIR / PENDING_HANDOFF
    try:
        if data is None:
            path.unlink(missing_ok=True)
        else:
            io_util.ensure_private_dir(path.parent)
            io_util.atomic_write_text(
                path,
                json.dumps(data, ensure_ascii=False, indent=1) + "\n",
                mode=0o600,
            )
    except OSError:
        pass


def open_in_ai(body: dict) -> tuple[int, dict]:
    """Hand one job to Cursor (Grok Build Desktop), Claude Code or Claude Desktop."""
    ref = str(body.get("ref") or "board").strip() or "board"
    mode = str(body.get("mode") or "default").strip()
    target = str(body.get("target") or "").strip().lower()
    if target not in AI_TARGETS:
        target = str(render.prefs().get("desk-ai-target") or "cursor")
        if target not in AI_TARGETS:
            target = "cursor"
    try:
        draft_num = int(body.get("draft") or 0)
    except (TypeError, ValueError):
        draft_num = 0
    question = str(body.get("question") or "").strip()
    follow_up = str(body.get("follow_up") or "").strip()
    raw_images = body.get("images") if isinstance(body.get("images"), list) else []

    stamp = f"ai-{int(time.time())}-{secrets.token_hex(2)}"
    saved_imgs = serve_asks._save_ask_images(stamp, raw_images)

    ticket, item = serve_asks.find_subject(ref)
    t_ref = str(ticket.get("ref") or ticket.get("id") or "")
    t_gid = str(ticket.get("id") or "")
    internal_url = str((ticket.get("internal_ticket") or {}).get("url") or "")
    internal_gid_m = re.search(r"/task/(\d{10,})", internal_url)
    internal_gid = internal_gid_m.group(1) if internal_gid_m else ""
    thread_urls = [
        str(th.get("url") or "")
        for th in (ticket.get("threads") or [])
        if str(th.get("url") or "").startswith("https://")
        and "slack.com" in str(th.get("url") or "")
    ][:3]

    is_board = ref in ("board", "day", "desk") or not (item or ticket)
    if item:
        subj = f"Job {item.get('id')}"
        head = f"DANDORI Job {item.get('id')} ({t_ref}): {item.get('title', '')}"
        if draft_num:
            head += f", Draft {draft_num}"
        session_key = f"item:{item.get('id')}"
        session_name = f"DANDORI Job {item.get('id')}: {item.get('title', '')}"
    elif ticket and not is_board:
        subj = f"ticket {t_ref}"
        t_title = ticket.get("title_en") or ticket.get("title_ja") or ""
        head = f"DANDORI ticket {t_ref}: {t_title}"
        session_key = f"ticket:{t_ref}"
        session_name = f"DANDORI {t_ref}: {t_title}"
    else:
        subj = "the board"
        head = f"The {settings.client_short()} DANDORI board."
        session_key = ""
        session_name = f"DANDORI board {time.strftime('%d %b')}"
    session_name = re.sub(r"\s+", " ", session_name).strip()
    if len(session_name) > 60:
        session_name = session_name[:59].rstrip() + "…"

    fetch_bits = []
    if ticket:
        if re.fullmatch(r"\d+", t_gid):
            fetch_bits.append(f"Asana task `{t_gid}` (and `get_attachments` if a file was added)")
        if internal_gid:
            fetch_bits.append(f"internal Asana build `{internal_gid}`")
        if thread_urls:
            fetch_bits.append("Slack thread(s) " + ", ".join(thread_urls))
    sources_txt = "; ".join(fetch_bits) if fetch_bits else "the linked Asana task and Slack threads"

    if question:
        task = [
            "Answer the question in my first message. Use this file first, and fetch only what it does not hold.",
        ]
    elif mode == "catchup" and ticket:
        task = [
            f"Check only what arrived on {sources_txt} after the latest timestamp recorded below.",
            "Tell me what changed and what I should do next, and update this ticket's open jobs (steps, drafts) on the board if it moved them.",
        ]
    elif mode == "work" and not is_board and not draft_num:
        task = [f"Help me finish {subj} step by step:"]
        n = 1
        if ticket and fetch_bits:
            task.append(
                f"{n}. **Freshness**: check {sources_txt} for anything after the latest timestamp below, and say what is new."
            )
            n += 1
        task += [
            f"{n}. **Done vs remaining**: a short checklist of what is done and each step left, marked as yours (AI) or mine (browser, judgement, a person, approval).",
            f"{n + 1}. **Do every safe step now**: read-only checks (replica, Asana, Slack, local files), exact values, links and drafts, so nothing is left unverified.",
            f"{n + 2}. **Walk me through the first step that needs me**: the link, the values or draft, and what to drop back here (a confirmation, a screenshot) so we can finish it and tick the board.",
        ]
    elif item and draft_num:
        task = [
            f"Summarize Draft {draft_num} in one line, check its facts and links against this file, and wait for my edit or approval."
        ]
    elif item:
        task = [
            f"Show a done-vs-remaining checklist for {subj}, run any safe read-only check you can, and tee up the next step."
        ]
    elif not is_board:
        task = [f"Show where {subj} stands and tee up the next step."]
    else:
        task = ["Wait for my instruction. The board digest is below."]

    prof_rel = settings.client_rel(settings.PROFILE)
    session_md = "\n".join(
        [
            f"# This session: {head}",
            "",
            f"Opened from the DANDORI page at {time.strftime('%H:%M')}.",
            "",
            *task,
            "",
            "This file already holds the workspace paths and this spot's board context, so skip "
            f"`settings.py`, `board.json`, `desk.md` and `config.json`; read `{prof_rel}` only when "
            "drafting a message or checking a client rule.",
            "Write board changes through `./core/apply.py` (one patch) or `./core/tick.py`, or the "
            "`dandori_apply_patch` / `dandori_tick` tools. Never send anything, or write to PROD, "
            "without my explicit approval.",
        ]
    )
    if saved_imgs:
        session_md += "\n\nI attached screenshot(s); look at them before answering:\n" + "\n".join(
            f"- `{ROOT / p}`" for p in saved_imgs
        )
    md = mcp_server.build_context_bundle(
        ref,
        draft_num=draft_num,
        include_db=bool(body.get("include_db")),
        include_prep=mode not in ("work", "catchup"),
    )
    if follow_up:
        md += f"\n\n## Earlier Ask Exchange on Card\n\n{follow_up}\n"

    slug = (
        re.sub(
            r"[^A-Za-z0-9._-]+",
            "-",
            f"{ref}" + (f"-draft-{draft_num}" if draft_num else ""),
        ).strip("-")[:64]
        or "board"
    )
    if not ref.isascii():
        slug += "-" + hashlib.sha1(ref.encode("utf-8")).hexdigest()[:8]
    ctx_file = settings.TMP_DIR / f"ai-{slug}.md"
    io_util.ensure_private_dir(ctx_file.parent)
    io_util.atomic_write_text(ctx_file, session_md + "\n\n---\n\n" + md + "\n", mode=0o600)
    abs_ctx = str(ctx_file.resolve())
    try:
        rel_ctx = str(ctx_file.relative_to(ROOT))
    except ValueError:
        rel_ctx = abs_ctx

    if question:
        ask_line = question
    elif mode == "catchup" and ticket:
        ask_line = f"What is new on {subj} since the last recorded reply?"
    elif mode == "work" and not is_board and not draft_num:
        ask_line = f"Help me finish {subj} step by step."
    elif item and draft_num:
        ask_line = f"Check Draft {draft_num} and wait for my edit or approval."
    elif not is_board:
        ask_line = f"Where does {subj} stand, and what is next?"
    else:
        ask_line = "Read it and wait for my instruction."
    prompt_text = (
        f"{head}\n"
        f"Read `{abs_ctx}` first: it holds this job's context and what this session is for.\n\n"
        f"{ask_line}"
    )
    pending = {
        "created_at": time.time(),
        "subject": head,
        "ref": ref,
        "key": session_key,
        "draft": draft_num,
        "context_file": abs_ctx,
        "prompt": prompt_text,
    }
    base = {"target": target, "context_file": rel_ctx}

    if target == "claude-code":
        found = _find_claude_cli()
        if not found:
            copied = _to_clipboard(prompt_text)
            return 200, {
                **base,
                "opened": False,
                "fallback_copy": "" if copied else prompt_text,
                "message": "Claude Code CLI not found; prompt copied",
            }
        argv, text, message = [found], prompt_text, "Claude Code started in Terminal"
        prev, live = handoff_hook.recall_session(session_key)
        if prev:
            argv += ["--resume", prev]
            if live:
                argv.append("--fork-session")
            argv += ["-n", session_name]
            text = (
                f"{head}\nBack on this from the DANDORI page at {time.strftime('%H:%M')}. "
                f"Re-read `{abs_ctx}`: it has been rewritten with the board as it is now, "
                "so trust it over what this session read earlier.\n\n" + ask_line
            )
            message = (
                f"Forked {subj}'s open session in Terminal"
                if live
                else f"Continued {subj}'s session in Terminal"
            )
        else:
            new_id = str(uuid.uuid4())
            argv += ["--session-id", new_id, "-n", session_name]
            handoff_hook.remember_session(session_key, new_id, "terminal")
        try:
            _set_pending_handoff(None)
            _launch_in_terminal(target, argv, text)
        except (OSError, subprocess.SubprocessError) as exc:
            return 500, {"error": f"could not launch Claude Code: {exc}"}
        return 200, {**base, "opened": True, "message": message}

    if target == "claude-desktop":
        claude_app = _find_claude_app()
        if not claude_app:
            copied = _to_clipboard(prompt_text)
            return 200, {
                **base,
                "opened": False,
                "fallback_copy": "" if copied else prompt_text,
                "message": "Claude app not found; prompt copied",
            }
        _set_pending_handoff(pending)
        try:
            if not _claude_links_blocked():
                deeplink = (
                    "claude://code/new?folder="
                    + quote(str(ROOT), safe="")
                    + "&q="
                    + quote(prompt_text, safe="")
                )
                subprocess.run(["open", deeplink], timeout=5, check=False)
                return 200, {**base, "opened": True, "message": "Opened in Claude's Code tab"}
            copied = _to_clipboard(prompt_text)
            subprocess.run(["open", "-a", claude_app], timeout=5, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            return 500, {"error": f"could not launch Claude: {exc}"}
        return 200, {
            **base,
            "opened": True,
            "fallback_copy": "" if copied else prompt_text,
            "message": "Code tab: ⌘N on DANDORI, then ⌘V",
        }

    cursor_app = _find_cursor_app()
    if not cursor_app:
        copied = _to_clipboard(prompt_text)
        return 200, {
            **base,
            "opened": False,
            "fallback_copy": "" if copied else prompt_text,
            "message": "Cursor / Grok Build not found; prompt copied",
        }
    app = ide.info(cursor_app)
    try:
        _cursor_focus_folder(cursor_app, ROOT, app["exe"])
        if not _cursor_prompt_ok(prompt_text):
            copied = _to_clipboard(prompt_text)
            return 200, {
                **base,
                "opened": True,
                "fallback_copy": "" if copied else prompt_text,
                "message": "Too long for a link: paste in a new chat",
            }
        deeplink = (
            f"{app['scheme']}://anysphere.cursor-deeplink/prompt?workspace="
            + quote(ROOT.name, safe="")
            + "&mode=agent&text="
            + quote(prompt_text, safe="")
        )
        subprocess.run(["open", deeplink], timeout=5, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return 500, {"error": f"could not launch {app['name']}: {exc}"}
    return 200, {**base, "opened": True, "message": f"Opened in {app['name']} on DANDORI"}
