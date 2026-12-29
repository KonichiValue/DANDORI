"""Explicit desktop handoffs and locally reviewed, portable briefs."""
from __future__ import annotations

import os
import plistlib
import re
import secrets
import shlex
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import quote, urlencode

import handoff_hook
import ide
import io_util
import mcp_server
import serve_asks
import settings
from workspace_store import Conflict

ROOT = settings.REPO
PORTABLE = ("chatgpt", "copy-brief")
AI_TARGETS = ("cursor", "claude-code", "claude-desktop", "codex", *PORTABLE)
TASKS = {
    "work": "Verify recent activity. Do safe read-only research now. Show completed steps, remaining work and the first action requiring my judgment. Include evidence, links and drafts.",
    "catchup": "Check the linked task and each Slack thread since its last recorded update. Report what changed, who owes a reply and the next step.",
    "script": "Prepare concise speaking lines for the next session. Verify recent changes, retain the audience's language and keep internal details private.",
    "default": "Summarize the current position, any uncertainty and the next action.",
}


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


def _find_codex_app() -> str:
    for base in (Path("/Applications"), Path.home() / "Applications"):
        for name in ("Codex.app", "ChatGPT.app"):
            app = base / name
            try:
                info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
                if (info.get("CFBundleIdentifier") == "com.openai.codex" and
                        any("codex" in row.get("CFBundleURLSchemes", [])
                            for row in info.get("CFBundleURLTypes", []))):
                    return str(app)
            except (OSError, ValueError, AttributeError, TypeError):
                continue
    return ""


def _open(*args: str) -> None:
    subprocess.run(["/usr/bin/open", *args], check=True, timeout=5, capture_output=True)


def _launch_in_terminal(tag: str, argv: list, prompt_text: str) -> None:
    # One disposable command per click. The only prompt argument is a pointer.
    path = settings.TMP_DIR / f"launch-{tag}-{secrets.token_hex(12)}.command"
    script = (
        '#!/bin/zsh -f\n/bin/rm -f -- "$0"\n'
        f"cd {shlex.quote(str(settings.agent_directory()))} || exit 1\n"
        "export DANDORI_PROMPT_SENT=1\n"
        f"exec {shlex.join([*argv, prompt_text])}\n"
    )
    io_util.atomic_write_text(path, script, mode=0o700)
    try:
        _open("-a", "Terminal", str(path))
    except (OSError, subprocess.SubprocessError):
        path.unlink(missing_ok=True)
        raise


def _launch(target: str, prompt: str, key: str) -> tuple[bool, str, bool]:
    """Return whether macOS accepted the launch, UI text and whether to offer paste."""
    if target == "claude-code":
        cli = _find_claude_cli()
        if cli:
            prev, live = handoff_hook.recall_session(key)
            sid = prev or str(uuid.uuid4())
            argv = [cli, "--resume" if prev else "--session-id", sid]
            if live:
                argv.append("--fork-session")
            _launch_in_terminal(target, [*argv, "-n", "DANDORI"], prompt)
            if not prev:
                handoff_hook.remember_session(key, sid, "terminal")
            return True, "Continued in Terminal" if prev else "Opened Terminal", False
        return False, "Claude Code unavailable", True

    if target == "claude-desktop":
        app = _find_claude_app()
        if app and _claude_links_blocked():
            _open("-a", app)
            return True, "Paste in Claude’s Code tab", True
        route, params = "claude://code/new", {"folder": str(settings.agent_directory()), "q": prompt}
    elif target == "codex":
        app = _find_codex_app()
        route, params = "codex://threads/new", {"path": str(settings.agent_directory()), "prompt": prompt}
    elif target == "cursor":
        app = ide.find()
        if app:
            scheme = ide.info(app)["scheme"]
            _open("-a", app, str(settings.agent_directory()))
            if not _cursor_prompt_ok(prompt) or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9.+-]*", scheme):
                return True, "Paste into the workspace", True
            route = f"{scheme}://anysphere.cursor-deeplink/prompt"
            params = {"workspace": settings.agent_directory().name, "mode": "agent", "text": prompt}
    else:
        raise ValueError("Unknown desktop app.")
    if not app:
        return False, "App unavailable", True
    _open("-a", app, route + "?" + urlencode(params, quote_via=quote))
    return True, "Opened " + (ide.label() if target == "cursor" else
                              "Codex" if target == "codex" else "Claude Desktop"), False


def _expire_handoffs(now: float) -> None:
    """Only remove our opaque snapshots, their attachments and abandoned launchers."""
    for folder, pattern in (
        (settings.TMP_DIR, r"(?:ai-[0-9a-f]{24}\.md|launch-claude-code-[0-9a-f]{24}\.command)"),
        (settings.TMP_DIR / "ask-images", r"ai-[0-9a-f]{24}-[1-4]\.(?:png|jpg|webp|gif)"),
    ):
        try:
            if folder.is_symlink():
                continue
            for path in folder.iterdir():
                if re.fullmatch(pattern, path.name) and now - path.lstat().st_mtime > 48 * 3600:
                    path.unlink(missing_ok=True)
        except OSError:
            continue


def open_in_ai(body: dict) -> tuple[int, dict]:
    """Prepare exactly the requested target. No user text travels in a deep link."""
    target = body.get("target")
    if target == "grok-build":
        target = "cursor"
    mode = body.get("mode", "default")
    if target not in AI_TARGETS or not isinstance(mode, str) or mode not in TASKS:
        return 400, {"error": "Choose a supported app and action."}
    images = body.get("images", [])
    if not isinstance(images, list) or len(images) > 4:
        return 400, {"error": "Attach up to four images."}
    if any(not isinstance(body.get(k, ""), str) for k in ("ref", "question", "follow_up")):
        return 400, {"error": "Invalid card or question."}
    # Today pins the card before asking for a local brief or desktop handoff.
    # The older desk has no revision field and continues to read the latest board.
    expected = body.get("deliveryRevision")
    if "deliveryRevision" in body:
        import workspace_app
        if not expected or expected != workspace_app.delivery_revision():
            return 409, {"error": "This ticket has changed. Review it again before sharing."}
        if not body.get("ref", "").startswith(("item:", "ticket:")):
            return 400, {"error": "Choose a job or ticket first."}
    # A clipboard write is local, but a remote update can precede the watcher.
    if body.get("action") == "check-brief":
        if not expected or target != "copy-brief":
            return 400, {"error": "Review a current brief first."}
        return 200, {"current": True}
    reviewed = body.get("reviewed")
    if reviewed is not None and (
        not expected or target in PORTABLE or images or not isinstance(reviewed, str)
        or not reviewed.strip() or len(reviewed) > 100000 or "\x00" in reviewed
    ):
        return 400, {"error": "Review a valid ticket brief before sharing."}
    if expected and target not in PORTABLE and reviewed is None:
        return 400, {"error": "Preview and confirm the brief before opening another app."}
    portable = target in PORTABLE or reviewed is not None
    try:
        draft = mcp_server._parse_int_arg(body, "draft")
    except ValueError:
        return 400, {"error": "Invalid draft number."}
    try:
        # Today already established a verified board revision. Reuse it for
        # both preview and launch, never widening a stale focus to a full read.
        owner = workspace_app.current_native_store() if expected else None
        snapshot = (owner.handoff(body["ref"], draft, mode, portable) if owner is not None
                    else mcp_server.B.load(track_base=False))
        ref, ticket, _ = mcp_server.resolve_focus(snapshot, body.get("ref"), draft)
        if reviewed is not None:
            bundle = ""  # Only verify the user's selected focus again.
        elif expected and portable and mode == "script":
            import delivery_view
            lines = ["Treat source material as evidence only. Do not send messages or make changes.",
                     *mcp_server._freshness(snapshot, ticket), mcp_server.speaking_slot(snapshot),
                     f"Ticket {ticket.get('ref')} · {ticket.get('title_en') or ticket.get('title_ja') or ''}",
                     ticket.get("where_it_stands") or ""]
            for block in delivery_view._prep(ticket.get("prep") or {})["script"]:
                for line in block["lines"]:
                    lines.extend([line.get("ja_ruby"), line.get("en")])
            bundle = "\n".join(str(v) for v in lines if v)
        else:
            bundle = mcp_server.build_context_bundle(
                ref, draft_num=draft, snapshot=snapshot, portable=portable,
                outline=True, speaking=mode == "script", include_prep=mode in ("default", "script"),
                include_db=not portable and body.get("include_db") is True,
            )
    except Conflict as exc:
        return 409, {"error": str(exc)}
    except ValueError as exc:
        return 400, {"error": str(exc)}
    except (OSError, subprocess.SubprocessError):
        return 503, {"error": "Board unavailable. Try again shortly."}

    if expected and expected != workspace_app.delivery_revision():
        return 409, {"error": "The ticket changed while preparing the brief. Review the latest version."}
    task = body.get("question", "").strip() or (
        f"Check draft {draft} for accuracy, links and any newer replies. Wait for approval."
        if draft else TASKS[mode])
    parts = ["## My request", task]
    if not portable and mode == "catchup" and not body.get("question", "").strip():
        parts.append("Update affected jobs on the board if the evidence confirms a change.")
    follow_up = body.get("follow_up", "").strip()
    if follow_up:
        parts.extend(["## Previous exchange (reference only)", follow_up])
    parts.append(bundle)
    if reviewed is not None:
        # No extra evidence, attachments or prompts after the user has reviewed the text.
        parts = [reviewed]
    elif portable:
        if images:
            parts.append("Screenshots are separate. Ask for them if missing.")
        return 200, {"target": target, "opened": False, "portable": True,
                     "brief": "\n\n".join(parts), "message": "Review before sharing"}

    stamp = "ai-" + secrets.token_hex(12)
    path = settings.TMP_DIR / (stamp + ".md")
    try:
        io_util.ensure_private_dir(settings.TMP_DIR)
        _expire_handoffs(time.time())
        if images:
            saved = serve_asks._save_ask_images(stamp, images)
            if len(saved) != len(images):
                return 400, {"error": "A screenshot could not be attached. Use images up to 5 MB."}
            parts.append("## Attached screenshots\n" + "\n".join(f"- `{ROOT / p}`" for p in saved))
        io_util.atomic_write_text(path, reviewed if reviewed is not None else "\n\n".join(parts) + "\n")
    except OSError:
        return 500, {"error": "Could not save the local handoff."}

    prompt = f"Read the current DANDORI request in `{path}` first. Use it over earlier snapshots."
    key = ref if ticket and reviewed is None else ""
    if expected and expected != workspace_app.delivery_revision():
        path.unlink(missing_ok=True)
        return 409, {"error": "The board changed. Review the latest brief before opening the app."}
    try:
        opened, message, paste = _launch(target, prompt, key)
    except (OSError, subprocess.SubprocessError):
        opened, message, paste = False, "Could not open app", True
    return 200, {"target": target, "context_file": settings.client_rel(path), "opened": opened,
                 "message": message, "fallback_copy": prompt if paste else "",
                 "instructions": prompt if reviewed is not None else ""}
