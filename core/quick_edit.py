#!/usr/bin/env python3
"""Fast, capable in-app AI answers and surgical revisions across DANDORI.

Supports four scopes (`kind`):
- `draft`: explain/fact-check any line in a draft, or revise the draft in place (+ Undo)
- `script`: explain/fact-check speaking lines on `What I say`, or revise them in place (+ Undo)
- `ticket`: ask any question about a ticket/walkthrough (with visual step diagrams & evidence
            thumbnails), or rewrite `prep.explainer` in place (+ Undo)
- `job`: walk through a job's steps concretely, or tighten `where_it_stands` / `steps` (+ Undo)

The model picker reads Claude Code settings for each conversation. Auto delegates
selection to the installed client, including when repairing a structured answer.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

CORE = Path(__file__).resolve().parent
sys.path.insert(0, str(CORE))

import agent  # noqa: E402
import board as B  # noqa: E402
import keep  # noqa: E402
import plugins  # noqa: E402
import render  # noqa: E402
import settings  # noqa: E402
import tick as T  # noqa: E402

_undo_lock = threading.Lock()
_undos: dict[str, dict] = {}
MAX_UNDOS = 60
MAX_TOKENS = 12000

JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", re.I)
DATA_IMG_RE = re.compile(r"^data:(image/(?:png|jpeg|jpg|webp|gif));base64,([A-Za-z0-9+/=\s]+)$")
IMG_EXT_RE = re.compile(r"\.(png|jpe?g|webp|gif)$", re.I)


def _gateway_base_url() -> str:
    if os.environ.get("ANTHROPIC_BASE_URL"):
        return os.environ["ANTHROPIC_BASE_URL"].rstrip("/")
    try:
        conf = json.loads((Path.home() / ".claude/settings.json").read_text(encoding="utf-8"))
        url = str((conf.get("env") or {}).get("ANTHROPIC_BASE_URL") or "").strip()
        return url.rstrip("/")
    except (OSError, ValueError):
        return ""


def _parse_json_obj(raw: str) -> dict | None:
    text = (raw or "").strip()
    if not text:
        return None
    m = JSON_FENCE_RE.search(text)
    if m:
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(text[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    return None


def _image_blocks(raw_images: list) -> list[dict]:
    blocks: list[dict] = []
    if not isinstance(raw_images, list):
        return blocks
    for entry in raw_images[:4]:
        if not isinstance(entry, dict):
            continue
        m = DATA_IMG_RE.match(str(entry.get("data") or ""))
        if not m:
            continue
        media = "image/jpeg" if m.group(1) == "image/jpg" else m.group(1)
        b64 = re.sub(r"\s+", "", m.group(2))
        if len(b64) > 7_000_000:
            continue
        blocks.append({
            "type": "image",
            "source": {"type": "base64", "media_type": media, "data": b64},
        })
    return blocks


def _resolve_local_doc(path_str: str) -> Path | None:
    raw = str(path_str or "").strip()
    if not raw or raw.startswith(("http://", "https://")) or "\x00" in raw:
        return None
    allowed_roots = (
        settings.DOCS_DIR.resolve(),
        (settings.TMP_DIR / "ask-images").resolve(),
    )

    def _within_allowed(path: Path) -> Path | None:
        try:
            if path.is_symlink():
                return None
            resolved = path.resolve()
            if not resolved.is_file():
                return None
            if any(resolved.is_relative_to(root) for root in allowed_roots):
                return resolved
        except (OSError, ValueError):
            return None
        return None

    if not Path(raw).is_absolute():
        direct = _within_allowed(settings.REPO / raw)
        if direct is not None:
            return direct
    rel = re.sub(r"^(?:clients/[^/]+/)?(?:docs|scripts)/", "", raw).lstrip("/")
    if not rel or ".." in Path(rel).parts:
        return None
    for base in allowed_roots:
        found = _within_allowed(base / rel)
        if found is not None:
            return found
    return None


def _doc_urls(path_or_url: str) -> tuple[str, str]:
    """Return `(server_href, relative_fallback_href)` for an image/file."""
    raw = str(path_or_url or "").strip()
    if raw.startswith(("http://", "https://")):
        return raw, raw
    rel = re.sub(r"^(?:clients/[^/]+/)?(?:docs|scripts)/", "", raw).lstrip("/")
    name = rel or Path(raw).name
    return f"/doc/{name}", f"../docs/{name}"


def _ticket_visuals(ticket: dict) -> list[dict]:
    """Collect visual screenshots/diagrams attached to this ticket or its items."""
    seen: set[str] = set()
    out: list[dict] = []
    exp_vis = ((ticket.get("prep") or {}).get("explainer") or {}).get("visuals") or []
    candidates: list[dict] = [v for v in exp_vis if isinstance(v, dict)]
    for item in reversed(ticket.get("items") or []):
        for f in ((item.get("prepared") or {}).get("files") or []):
            if isinstance(f, dict):
                candidates.append(f)

    for f in candidates:
        raw = str(f.get("path") or f.get("url") or "").strip()
        if not raw or not IMG_EXT_RE.search(raw) or raw in seen:
            continue
        seen.add(raw)
        href, fallback = _doc_urls(raw)
        out.append({
            "raw_path": raw,
            "href": href,
            "fallback": fallback,
            "label": str(f.get("label") or Path(raw).name),
            "caption": str(f.get("caption") or f.get("where") or ""),
        })
    return out[:6]


def _auto_evidence_blocks(ticket: dict, max_imgs: int = 2) -> list[dict]:
    """Load up to `max_imgs` small local screenshots from the ticket so Opus can
    visually inspect the actual Kraken UI / PDF evidence when answering."""
    blocks: list[dict] = []
    total_bytes = 0
    for vis in _ticket_visuals(ticket):
        if len(blocks) >= max_imgs:
            break
        local = _resolve_local_doc(vis["raw_path"])
        if not local:
            continue
        try:
            data = local.read_bytes()
        except OSError:
            continue
        if not data or len(data) > 1_800_000 or (total_bytes + len(data)) > 2_800_000:
            continue
        ext = local.suffix.lower().lstrip(".")
        media = (
            "image/png" if ext == "png"
            else "image/webp" if ext == "webp"
            else "image/gif" if ext == "gif"
            else "image/jpeg"
        )
        blocks.append({
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media,
                "data": base64.b64encode(data).decode("ascii"),
            },
        })
        total_bytes += len(data)
    return blocks


def _board_links(board: dict) -> list[dict]:
    """Every ticket on the board by name and link, so an ask can link a ticket
    a draft names (a parent, a 件名 field value, a sibling) instead of saying it
    has no URL. Internal tickets are marked, because those never reach the client."""
    out: list[dict] = []
    for t in board.get("tickets") or []:
        if not isinstance(t, dict):
            continue
        url = str(t.get("asana_url") or "").strip()
        if url:
            out.append({
                "ref": t.get("ref"),
                "title_ja": t.get("title_ja"),
                "title_en": t.get("title_en"),
                "url": url,
            })
        it = t.get("internal_ticket")
        if isinstance(it, dict) and str(it.get("url") or "").strip():
            out.append({
                "ref": t.get("ref"),
                "title_en": it.get("name"),
                "url": str(it["url"]).strip(),
                "internal": True,
            })
    return out


LINK_RULE = (
    "- Links: when a draft names a ticket, a parent ticket, a field value that is a ticket's title "
    "(such as a 件名 like `219_...`) or a sibling task, look it up in `board_links` by `title_ja`, "
    "`title_en` or `ref` and use that `url`. Also look for URLs in the ticket's events, steps and "
    "prepared sources. Never answer that you have no link before checking all of these. Entries "
    "marked `internal` never go into a client-facing draft. Only when nothing matches, say exactly "
    "which name you searched for. An Asana comment never links the ticket it is posted in, and "
    "a link goes in only when the draft names that thing or it holds discussion the reader needs; "
    "never add links just because they exist.\n"
)


def _form_for(d: dict) -> dict | None:
    """The workflow form a new post to this draft's channel has to fill, if any.

    Same match as `audit.check_form_channels`: the channel id or name in the
    target or link, and not a reply inside an existing thread.
    """
    target = str(d.get("target") or "")
    link = str(d.get("link") or "")
    if "thread_ts=" in link or "reply" in target.lower():
        return None
    for form in settings.section("slack").get("form_channels") or []:
        if not isinstance(form, dict) or not (form.get("fields") or form.get("forms")):
            continue
        names = [str(form.get(k)) for k in ("channel", "name") if form.get(k)]
        if any(n in target or n in link for n in names):
            return form
    return None


def _form_rule(form: dict | None) -> str:
    if not form:
        return ""
    return (
        "This draft is a NEW post to a channel that only takes requests through a Slack workflow "
        "form. A free message there is wrong. When you edit, write the draft as that form: each "
        "field label below on its own line in **bold**, in this order, with the answer under it. "
        "When several kinds are listed, pick the one that fits (follow `note`), and say which in "
        "`summary`. Keep ask-don't-propose inside the answers. Never invent a link or a date: "
        "leave `(to fill)` where the owner has to add one.\n"
        f"```json\n{json.dumps(form, ensure_ascii=False, indent=2)}\n```\n\n"
    )


def _ticket_context(ticket: dict, board: dict | None = None) -> dict:
    """Rich, self-contained ticket + items + prepared findings context so inline AI
    never answers blind or misses an engineer/client nuance."""
    items_ctx = []
    all_items = list(ticket.get("items") or [])
    open_items = [i for i in all_items if i.get("state") not in B.CLOSED_STATES]
    closed_items = [i for i in all_items if i.get("state") in B.CLOSED_STATES][-2:]
    for it in open_items + closed_items:
        prep = it.get("prepared") or {}
        items_ctx.append({
            "id": it.get("id"),
            "state": it.get("state"),
            "title": it.get("title"),
            "where_it_stands": it.get("where_it_stands"),
            "steps": it.get("steps"),
            "done_when": it.get("done_when"),
            "progress_note": it.get("progress_note"),
            "waits_on": it.get("waits_on"),
            "prepared": {
                "conclusion": prep.get("conclusion"),
                "findings": (prep.get("findings") or [])[:5],
                "unanswered": prep.get("unanswered"),
                "notes": (prep.get("notes") or [])[:3],
                "files": [
                    {"label": f.get("label"), "path": f.get("path") or f.get("url"), "where": f.get("where")}
                    for f in (prep.get("files") or [])[:6]
                    if isinstance(f, dict)
                ],
                "sources": (prep.get("sources") or [])[:4],
            } if prep else None,
            "unsent_drafts": [
                {
                    "draft_number": idx,
                    "target": d.get("target"),
                    "language": d.get("language"),
                    "body_ruby": d.get("body_ruby"),
                    "body_en": d.get("body_en") or d.get("body"),
                }
                for idx, d in enumerate(B.drafts(it), 1)
                if B.unsent(d)
            ],
        })

    out = {
        "ticket_ref": ticket.get("ref"),
        "title_en": ticket.get("title_en"),
        "title_ja": ticket.get("title_ja"),
        "asana_url": ticket.get("asana_url"),
        "asana": ticket.get("asana"),
        "where_it_stands": ticket.get("where_it_stands"),
        "internal_ticket": ticket.get("internal_ticket"),
        "closes_when": ticket.get("closes_when"),
        "threads": ticket.get("threads"),
        "terms": (ticket.get("terms") or [])[:8],
        "recent_events": (ticket.get("events") or [])[-10:],
        "prep": ticket.get("prep"),
        "items": items_ctx,
    }
    if board is not None:
        out["board_checked_at"] = board.get("checked_at")
        out["board_links"] = _board_links(board)
    return out


def _board_mtime() -> int:
    try:
        return B.BOARD.stat().st_mtime_ns
    except OSError:
        return 0


def _apply_tick(tick_spec: object, default_item_id: str | None = None) -> bool:
    """Apply a structured `tick` status move from the AI via `core/tick.py`."""
    if not isinstance(tick_spec, dict):
        return False
    raw_id = tick_spec.get("item_id")
    item_id = str(raw_id if raw_id not in (None, "") else (default_item_id or "")).strip()
    if not item_id or not item_id.isdigit():
        return False
    mode = str(tick_spec.get("mode") or "").strip().lower()
    if mode not in ("done", "sent", "waiting", "mine", "dropped", "draft"):
        return False
    args = [sys.executable, str(CORE / "tick.py"), item_id]
    who = str(tick_spec.get("who") or "").strip()
    note = str(tick_spec.get("note") or "").strip()
    if mode == "draft":
        try:
            dn = int(tick_spec.get("draft") or 1)
        except (TypeError, ValueError):
            dn = 1
        args += ["--draft", str(max(1, dn))]
        if who:
            args += ["-w", who]
        if note:
            args += ["-n", note]
    elif mode == "waiting":
        if not who:
            return False
        args += ["-w", who]
        if note:
            args += ["-n", note]
    elif mode == "mine":
        args.append("--mine")
        if note:
            args += ["-n", note]
    elif mode == "dropped":
        args.append("--dropped")
        if note:
            args += ["-n", note]
    elif mode == "sent":
        args.append("--sent")
        if note:
            args += ["-n", note]
    elif mode == "done":
        if note:
            args += ["-n", note]
    proc = subprocess.run(
        args, cwd=str(settings.agent_directory()), capture_output=True, text=True, check=False,
    )
    return proc.returncode == 0


def _call_llm(
    system_prompt: str,
    user_prompt: str,
    model_id: str,
    images: list | None = None,
    extra_blocks: list[dict] | None = None,
    allow_tools: bool = True,
    preview_only: bool = False,
) -> tuple[str, str]:
    """Return `(raw_text, error)`.

    When `allow_tools=True` (default), runs Claude Code with `job="ask"` so the
    inline Ask AI has the exact same live MCP and repo tools as the refresher
    (Asana, Slack, Google, Notion, DB, Miro, Bash/Read/Grep).
    When `allow_tools=False` (JSON repair / house-style retry), uses direct
    HTTPS `/v1/messages` with a toolless CLI fallback for speed.
    """
    kind = agent.pick("claude")
    if kind is None:
        return "", "Claude Code is not configured on this Mac."

    api_key = kind.credential() or kind.wait_for_credential(patience=25)
    if not api_key:
        return "", "Could not read your model key from 1Password. Unlock 1Password and try again."

    img_blocks = (_image_blocks(images or []) + (extra_blocks or []))[:4]
    combined = f"{system_prompt}\n\n---\n\n{user_prompt}\n"

    if allow_tools:
        cmd = kind.command(model_id, effort=agent.effort_for("ask"), job="ask")
        if preview_only:
            # Keep evidence readers, but exclude shell, file changes and board actions.
            cmd[cmd.index("--tools") + 1] = "Read,Glob,Grep,ToolSearch"
            for name in ("Bash", "Write", "Edit", "NotebookEdit", "TodoWrite"):
                cmd += ["--disallowedTools", name]
        cmd += ["--output-format", "stream-json", "--verbose"]
        if img_blocks:
            cmd += ["--input-format", "stream-json"]
            stdin = json.dumps({
                "type": "user",
                "message": {"role": "user", "content": [*img_blocks, {"type": "text", "text": combined}]},
            }) + "\n"
        else:
            stdin = combined
        tool_timeout = 240
        try:
            proc = subprocess.run(
                cmd, input=stdin, text=True, capture_output=True,
                cwd=str(settings.agent_directory()), env=kind.env(), timeout=tool_timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            return "", f"The model timed out after {tool_timeout}s."
        for line in reversed(proc.stdout.splitlines()):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("type") == "result":
                if ev.get("is_error"):
                    return "", f"Model call failed: {str(ev.get('result') or '')[-240:]}"
                text = str(ev.get("result") or "").strip()
                if text:
                    return text, ""
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()[-240:]
            return "", f"Model call failed: {err}"
        return "", "Model call returned no result."

    base_url = _gateway_base_url()
    # A screenshot makes the model read and answer at length, often in
    # Japanese, which costs far more tokens and seconds than a text ask. The
    # old 4096-token / 55s budget cut such answers off mid-JSON, or timed the
    # HTTPS call out and fell back to a CLI run that never saw the image.
    timeout = 150 if img_blocks else 90

    if base_url and model_id != "auto":
        content: list[dict] = [*img_blocks, {"type": "text", "text": user_prompt}]
        payload = json.dumps({
            "model": model_id,
            "max_tokens": MAX_TOKENS,
            "system": system_prompt,
            "messages": [{"role": "user", "content": content}],
        }).encode("utf-8")
        for attempt in range(2):
            req = urllib.request.Request(
                f"{base_url}/v1/messages",
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    resp_obj = json.loads(resp.read().decode("utf-8"))
                parts = [
                    str(p.get("text") or "")
                    for p in (resp_obj.get("content") or [])
                    if isinstance(p, dict) and p.get("type") == "text"
                ]
                out_text = "".join(parts).strip()
                if out_text:
                    return out_text, ""
                break
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403) and attempt == 0:
                    kind.forget_credential()
                    api_key = kind.wait_for_credential(patience=20, fresh=True)
                    if api_key:
                        continue
                break
            except (OSError, ValueError):
                break

    cmd = [
        kind.binary, "--print", *([] if model_id == "auto" else ["--model", model_id]),
        "--tools", "",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--setting-sources", "user",
        "--settings", json.dumps({
            "apiKeyHelper": "printenv ANTHROPIC_API_KEY",
            "env": {"CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "0"},
        }),
    ]
    if img_blocks:
        # Plain --print takes text only, so a screenshot would silently be
        # dropped and the model would answer about an image it never saw.
        # stream-json input carries the image blocks through.
        cmd += ["--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
        stdin = json.dumps({
            "type": "user",
            "message": {"role": "user", "content": [*img_blocks, {"type": "text", "text": combined}]},
        }) + "\n"
    else:
        stdin = combined
    try:
        proc = subprocess.run(
            cmd, input=stdin, text=True, capture_output=True,
            cwd="/tmp", env=kind.env(), timeout=timeout + 15, check=False,
        )
    except subprocess.TimeoutExpired:
        return "", f"The model timed out after {timeout + 15}s."
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[-240:]
        return "", f"Model call failed: {err}"
    if not img_blocks:
        return proc.stdout.strip(), ""
    for line in reversed(proc.stdout.splitlines()):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "result":
            if ev.get("is_error"):
                return "", f"Model call failed: {str(ev.get('result') or '')[-240:]}"
            return str(ev.get("result") or "").strip(), ""
    return "", "Model call returned no result."


def _ask_json(
    system_prompt: str,
    user_prompt: str,
    model_id: str,
    images: list | None = None,
    extra_blocks: list[dict] | None = None,
    preview_only: bool = False,
) -> tuple[dict | None, str]:
    """`_call_llm` plus parsing. Returns `(parsed, error)`.

    A reply that is not valid JSON (cut off, or an unescaped quote in a long
    Japanese answer) gets one repair pass: the broken reply goes back as text,
    with no images, and the model returns the same content as valid JSON. The
    raw reply is kept in `logs/quick-edit-unparsed.log` so the next failure can
    be read rather than guessed at."""
    raw, err = _call_llm(system_prompt, user_prompt, model_id, images=images, extra_blocks=extra_blocks, allow_tools=True,
                         preview_only=preview_only)
    if err:
        return None, err
    parsed = _parse_json_obj(raw)
    if parsed:
        return parsed, ""
    _log_unparsed(raw)
    repair = (
        "The reply below was meant to be one JSON object matching the schema in the request, "
        "but it is not valid JSON (it may be cut off, or have an unescaped quote or newline).\n"
        "Return the same content as ONE valid JSON object and nothing else. "
        "If it was cut off, finish it briefly. Keep it shorter than the original.\n\n"
        f"Original request (for the schema):\n{user_prompt[-6000:]}\n\n"
        f"Broken reply:\n{raw[:20000]}"
    )
    raw2, err2 = _call_llm(system_prompt, repair, model_id, allow_tools=False)
    parsed2 = _parse_json_obj(raw2) if not err2 else None
    if parsed2:
        return parsed2, ""
    _log_unparsed(raw2 or err2)
    return None, "Could not parse AI response as JSON, even after a repair pass. Try again."


def _log_unparsed(raw: str) -> None:
    try:
        settings.LOGS_DIR.mkdir(parents=True, exist_ok=True)
        with (settings.LOGS_DIR / "quick-edit-unparsed.log").open("a", encoding="utf-8") as fh:
            fh.write(f"--- {settings.now().isoformat(timespec='seconds')} ({len(raw or '')} chars)\n{raw}\n")
    except OSError:
        pass


def _render_draft_payload(board_data: dict, item_id: str, draft_num: int) -> dict:
    glossed = render.apply_glossary(copy.deepcopy(board_data))
    _, g_item = B.by_id(glossed, item_id)
    if not g_item:
        return {}
    g_drafts = B.drafts(g_item)
    if not (1 <= draft_num <= len(g_drafts)):
        return {}
    d = g_drafts[draft_num - 1]
    is_ja = B.is_ja(d)
    link_url = str(d.get("link") or "")
    keep_links = (
        "canvas" in str(d.get("target") or "").lower()
        or "/docs/" in link_url
        or (not is_ja and "slack.com" in link_url)
    )
    if is_ja:
        raw_body = d.get("body_ruby") or d.get("body_ja") or d.get("body", "")
        body_html = render.draft_html(raw_body, ruby=True, keep_links=keep_links)
        en_html = render.draft_html(d.get("body_en"), keep_links=keep_links) if d.get("body_en") else ""
    else:
        raw_body = d.get("body_en") or d.get("body_ruby") or d.get("body", "")
        body_html = render.draft_html(raw_body, ruby=False, keep_links=keep_links)
        en_html = ""
    return {
        "is_ja": is_ja,
        "draft_body_html": body_html,
        "draft_en_html": en_html,
        "copy_plain": render.draft_plain(raw_body),
        "copy_html": render.draft_html(raw_body, ruby=False, keep_links=keep_links),
    }


def _render_script_payload(board_data: dict, ticket_ref: str) -> dict:
    glossed = render.apply_glossary(copy.deepcopy(board_data))
    t = next((x for x in glossed.get("tickets", []) if str(x.get("ref")) == ticket_ref), None)
    if not t:
        return {}
    blocks = (t.get("prep") or {}).get("script") or []
    return {"script_html": render.render_script(blocks)}


_BARE_KANJI_RE = re.compile(r"[一-龯々〆ヵヶ]{3,}")
_RUBY_TAG_RE = re.compile(r"\{[^|{}]+\|[^|{}]+\}")
_DEFAULT_OK_BARE = frozenset({
    "対応中", "対応済", "確認中", "確認済", "未対応", "未確認", "今日中", "大丈夫",
})


def _scan_readings(text: str, label: str, ok_bare: set[str], r_terms: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    stripped = _RUBY_TAG_RE.sub("", str(text or ""))
    for m in _BARE_KANJI_RE.finditer(stripped):
        if m.group(0) not in ok_bare:
            out.append(f"{label} has bare kanji compound {m.group(0)!r} without {{word|reading}} markup")
    for term in r_terms:
        if term in stripped:
            out.append(f"{label} has bare reading term {term!r} without {{word|reading}} markup")
    return out


def _validate_candidate(b: dict) -> list[str]:
    problems = list(B.check(b))
    for _name, fn in plugins.board_checks():
        try:
            res = fn(b)
        except TypeError:
            res = fn()
        if res:
            problems.extend(res)
    if settings.readings():
        ok_bare = set(settings.language().get("plain_runs") or []) | set(_DEFAULT_OK_BARE)
        r_terms = tuple(str(x) for x in (settings.language().get("reading_terms") or []) if x)
        for t in b.get("tickets", []):
            ref = t.get("ref")
            prep = t.get("prep") or {}
            for blk in (prep.get("script") or []):
                for ln in (blk.get("lines") or []):
                    problems.extend(_scan_readings(ln.get("ja_ruby") or "", f"spoken line on {ref}", ok_bare, r_terms))
            for qa in ((prep.get("explainer") or {}).get("if_asked") or []):
                if isinstance(qa, dict) and qa.get("say_ja"):
                    problems.extend(_scan_readings(qa.get("say_ja") or "", f"explainer if_asked on {ref}", ok_bare, r_terms))
    return problems


def _record_undo(snap: dict) -> str:
    token = secrets.token_urlsafe(10)
    with _undo_lock:
        _undos[token] = snap
        while len(_undos) > MAX_UNDOS:
            oldest = next(iter(_undos))
            _undos.pop(oldest, None)
    return token


def _fingerprint(data, snap):
    if "item_id" in snap:
        _, current = B.by_id(data, snap["item_id"])
    else:
        current = next((t for t in data["tickets"] if str(t.get("ref")) == snap["ticket_ref"]), None)
    return hashlib.sha256(json.dumps([str(B.BOARD), current], sort_keys=True).encode()).digest()


def undo(token: str) -> tuple[int, dict]:
    with _undo_lock:
        snap = _undos.pop(str(token or ""), None)
    if not snap:
        return 404, {"error": "nothing to undo (already undone or server restarted)"}

    b = B.load()
    if snap.get("after") != _fingerprint(b, snap):
        return 409, {"error": "This item changed after the edit. Undo would overwrite newer work."}
    kind = snap["kind"]
    if kind == "draft":
        _, item = B.by_id(b, snap["item_id"])
        if not item:
            return 404, {"error": "job not found"}
        ds = B.drafts(item)
        dn = snap["draft_num"]
        if not (1 <= dn <= len(ds)):
            return 404, {"error": "draft not found"}
        target_d = ds[dn - 1]
        for k in ("body_ruby", "body_en", "body", "body_ja", "language"):
            if k in snap["before"] and snap["before"][k] is not None:
                target_d[k] = snap["before"][k]
            elif k in snap["before"]:
                target_d.pop(k, None)
        B.save(b, require_current=True)
        return 200, {
            "undone": True,
            "summary": f"Restored previous Draft {dn}",
            **_render_draft_payload(b, snap["item_id"], dn),
        }

    if kind == "script":
        t = next((x for x in b.get("tickets", []) if str(x.get("ref")) == snap["ticket_ref"]), None)
        if not t or not isinstance(t.get("prep"), dict):
            return 404, {"error": "ticket prep not found"}
        t["prep"]["script"] = snap["before_script"]
        B.save(b, require_current=True)
        return 200, {
            "undone": True,
            "summary": "Restored previous speaking script",
            **_render_script_payload(b, snap["ticket_ref"]),
        }

    if kind == "ticket":
        t = next((x for x in b.get("tickets", []) if str(x.get("ref")) == snap["ticket_ref"]), None)
        if not t or not isinstance(t.get("prep"), dict):
            return 404, {"error": "ticket prep not found"}
        if snap.get("before_explainer") is None:
            t["prep"].pop("explainer", None)
        else:
            t["prep"]["explainer"] = snap["before_explainer"]
        B.save(b, require_current=True)
        return 200, {"undone": True, "summary": "Restored previous walkthrough", "reload": True}

    if kind == "job":
        _, item = B.by_id(b, snap["item_id"])
        if not item:
            return 404, {"error": "job not found"}
        for k, v in snap["before"].items():
            if v is None:
                item.pop(k, None)
            else:
                item[k] = v
        B.save(b, require_current=True)
        return 200, {"undone": True, "summary": f"Restored Job {snap['item_id']}", "reload": True}

    return 400, {"error": "unknown undo kind"}


def _clean_em_dashes(text: str, ja: bool = False) -> str:
    if not text or "—" not in text:
        return text
    return text.replace(" — ", "：" if ja else ", ").replace("—", "・" if ja else ", ")


ANSWER_SCHEMA_FIELDS = (
    '  "headline": "When action==\'answer\': 1 crisp bottom-line sentence answering directly (active voice, <=20 words).",\n'
    '  "bullets": ["When action==\'answer\': 2 to 4 short bullets (`**Label:** plain explanation`). Decode every Japanese/domain term, name who does what and on which screen/place, and call out plainly if the current draft/script has an error or ambiguity."],\n'
    '  "flow": [ { "who": "You · PROD Support Site", "step": "1. Short label", "detail": "Concrete action in plain words" } ],\n'
    '  "show_files": true,\n'
    '  "suggested_prompt": "Optional: ONLY when action==\'answer\' AND you spot a flaw, ambiguity, or better phrasing in the current text, write a 1-sentence edit instruction the owner can apply in 1 click (otherwise empty string)",\n'
    '  "tick": "Optional (omit or null when status did not change): if your live check or the owner\'s message shows a job\'s status moved (already posted, done, waiting on someone, back to owner, or dropped), set { \\"item_id\\": 126, \\"mode\\": \\"done\\" | \\"waiting\\" | \\"mine\\" | \\"dropped\\" | \\"draft\\", \\"who\\": \\"person when waiting\\", \\"note\\": \\"short reason\\", \\"draft\\": 1 }"'
)


def _format_answer_response(parsed: dict, ticket: dict) -> dict:
    """Build a rich, visual HTML + structured answer payload from `parsed`."""
    headline = _clean_em_dashes(str(parsed.get("headline") or parsed.get("summary") or "").strip())
    raw_bullets = parsed.get("bullets") if isinstance(parsed.get("bullets"), list) else []
    bullets = [_clean_em_dashes(str(x).strip()) for x in raw_bullets if str(x).strip()]
    if not headline and bullets:
        headline = bullets.pop(0)

    md_parts = []
    if headline:
        md_parts.append(f"**{headline}**")
    if bullets:
        # Strip only a list marker ("- " / "* "), never the first star of a
        # `**Label:**` bold, which used to leave "*Label:<b>..." on the card.
        md_parts.append("\n".join("- " + re.sub(r"^[-*•]\s+", "", b) for b in bullets))
    answer_md = "\n\n".join(md_parts)
    answer_html = render.answered(answer_md) if answer_md else ""

    flow_out = []
    for f in (parsed.get("flow") or [])[:4]:
        if isinstance(f, dict) and (f.get("step") or f.get("detail")):
            flow_out.append({
                "who": _clean_em_dashes(str(f.get("who") or "").strip()),
                "step": _clean_em_dashes(str(f.get("step") or "").strip()),
                "detail": _clean_em_dashes(str(f.get("detail") or "").strip()),
            })

    visuals = []
    if parsed.get("show_files"):
        for v in _ticket_visuals(ticket)[:4]:
            visuals.append({
                "href": v["href"],
                "fallback": v["fallback"],
                "label": v["label"],
                "caption": v["caption"],
            })

    suggested = _clean_em_dashes(str(parsed.get("suggested_prompt") or "").strip())
    plain_summary = headline + (
        " " + " ".join(re.sub(r"\*\*([^*]+)\*\*", r"\1", b) for b in bullets[:2])
        if bullets else ""
    )
    return {
        "action": "answer",
        "summary": plain_summary.strip() or "Answered.",
        "headline": headline,
        "answer_html": answer_html,
        "answer_text": answer_md,
        "flow": flow_out,
        "files": visuals,
        "suggested_prompt": suggested,
    }


# Every exchange in an Ask/Revise tray, kept on disk so the conversation is
# still there after the page reloads, the tray is closed, or the server
# restarts. Not in `render.SOURCES`: a new turn must not reload the page.
_hist_lock = threading.Lock()
MAX_HISTORY = 400
MAX_PRIOR_CHARS = 3200


def _history_file() -> Path:
    return settings.STATE_DIR / "quick-edit.json"


def _slot(kind: str, ref: str, draft) -> dict:
    kind = str(kind or "draft").strip()
    try:
        dn = int(draft or 1)
    except (TypeError, ValueError):
        dn = 1
    return {"kind": kind, "ref": str(ref or "").strip(), "draft": dn if kind == "draft" else 0}


def _same_slot(turn: dict, slot: dict) -> bool:
    return (
        turn.get("kind") == slot["kind"]
        and str(turn.get("ref") or "") == slot["ref"]
        and int(turn.get("draft") or 0) == slot["draft"]
    )


def _load_turns() -> list[dict]:
    try:
        data = json.loads(_history_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    turns = data.get("turns") if isinstance(data, dict) else None
    return [t for t in turns if isinstance(t, dict)] if isinstance(turns, list) else []


def _save_turns(turns: list[dict]) -> None:
    import io_util  # noqa: E402

    f = _history_file()
    io_util.ensure_private_dir(f.parent)
    io_util.atomic_write_text(
        f,
        json.dumps({"turns": turns[-MAX_HISTORY:]}, ensure_ascii=False, indent=1) + "\n",
        mode=0o600,
    )


def history(kind: str, ref: str, draft=1) -> list[dict]:
    """Turns for one tray, oldest first."""
    slot = _slot(kind, ref, draft)
    with _hist_lock:
        return [t for t in _load_turns() if _same_slot(t, slot)]


def clear_history(kind: str, ref: str, draft=1) -> int:
    slot = _slot(kind, ref, draft)
    with _hist_lock:
        turns = _load_turns()
        keep_turns = [t for t in turns if not _same_slot(t, slot)]
        _save_turns(keep_turns)
    return len(turns) - len(keep_turns)


def _prior_text(turns: list[dict]) -> str:
    parts = []
    for t in turns:
        if t.get("action") == "error":
            continue
        q = (f"Excerpt: {t['quote']}\n" if t.get("quote") else "") + f"User: {t.get('instruction', '')}"
        a = str(t.get("summary") or "")
        if t.get("action") == "edit":
            a = ("(edited, later undone) " if t.get("undone_at") else "(edited) ") + a
        parts.append(f"{q}\nAssistant: {a}")
    return "\n\n".join(parts)[-MAX_PRIOR_CHARS:]


def _record(body: dict, code: int, reply: dict, tier: str) -> dict:
    """Append one exchange to the store and return the turn as the tray draws it."""
    slot = _slot(body.get("kind"), body.get("ref"), body.get("draft"))
    ok = code == 200
    action = str(reply.get("action") or "answer") if ok else "error"
    turn = {
        "id": secrets.token_hex(4),
        "at": settings.now().isoformat(timespec="seconds"),
        **slot,
        "tier": tier,
        "instruction": str(body.get("instruction") or "").strip()[:4000],
        "quote": str(body.get("quote") or "").strip()[:400],
        "images": len(body.get("images") or []) if isinstance(body.get("images"), list) else 0,
        "action": action,
        "summary": str(reply.get("summary") or reply.get("error") or "").strip()[:2000],
    }
    if action == "answer":
        for k in ("answer_html", "answer_text", "flow", "files", "suggested_prompt", "reply_preview"):
            if reply.get(k):
                turn[k] = reply[k]
    if "reply_preview" in turn:
        turn["preview_revision"] = body.get("deliveryRevision")
    if action == "edit" and reply.get("undo_id"):
        turn["undo_id"] = reply["undo_id"]
    with _hist_lock:
        turns = _load_turns()
        turns.append(turn)
        _save_turns(turns)
    return turn


def _mark_undone(token: str) -> None:
    with _hist_lock:
        turns = _load_turns()
        for t in reversed(turns):
            if t.get("undo_id") == token:
                t["undone_at"] = settings.now().isoformat(timespec="seconds")
                _save_turns(turns)
                return


def _manual_draft(body):
    """Edit only existing language fields on the selected open draft. No provider calls."""
    import workspace_app
    data = B.load()
    if not body.get("deliveryRevision") or body["deliveryRevision"] != workspace_app.delivery_revision():
        return 409, {"error": "This draft changed. Copy your edits before reopening."}
    ref = str(body.get("ref", ""))
    number = body.get("draft")
    job = ref.partition(":")[2]
    _, item = B.by_id(data, job)
    drafts = B.drafts(item or {})
    if (not ref.startswith("item:") or type(number) is not int or not 1 <= number <= len(drafts)
            or item.get("state", "todo") not in ("todo", "hold") or not B.unsent(drafts[number - 1])):
        return 409, {"error": "This draft is no longer editable."}
    d = drafts[number - 1]
    fields = {"en": "body_en" if d.get("body_en") else "body",
              "ja": "body_ruby" if d.get("body_ruby") else "body_ja"}
    values = body.get("text")
    if not isinstance(values, dict) or not values or any(
            k not in fields or not d.get(fields[k]) or not isinstance(v, str)
            or not v.strip() or len(v) > 20000 for k, v in values.items()):
        return 400, {"error": "Keep each original language and use 1–20,000 characters."}
    baseline = set(_validate_candidate(data))
    before = {fields[k]: d[fields[k]] for k in values}
    for k, value in values.items():
        d[fields[k]] = value
    errors = [s for s in _validate_candidate(data) if s not in baseline]
    if errors:
        return 422, {"error": str(errors[0])}
    token = _commit_edit(data, dict(kind="draft", item_id=job, draft_num=number, before=before))
    return 200, {"action": "edit", "summary": "Draft saved locally.", "undo_id": token}


def review_models() -> dict[str, str]:
    """Use local policy and rolling aliases. Never take a CLI argument from the web view."""
    config = settings._claude_settings()
    env = config.get("env")
    env = env if isinstance(env, dict) else {}
    models = {"auto": "auto"}
    valid = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,149}(?:\[1m\])?")

    def add(key, value):
        if isinstance(value, str) and valid.fullmatch(value) and value not in models.values():
            models[key] = value

    for family in ("sonnet", "opus", "haiku"):
        key = f"ANTHROPIC_DEFAULT_{family.upper()}_MODEL"
        add(family, os.environ.get(key) or env.get(key) or settings.model_id(family))
    add("workspace", settings.env("ASK_MODEL") or settings.env("MODEL") or settings.section("ask").get("model"))
    allowed = config.get("availableModels")
    if isinstance(allowed, list):
        for name in allowed[:64]:
            if isinstance(name, str) and name not in models:
                add("model:" + name, name)
    return models


def model_choices() -> list[dict]:
    choices = []
    for key, name in review_models().items():
        label = "Auto · Claude Code default"
        if key.startswith("model:"):
            label = name
        elif key != "auto":
            label = f"{key.title()} · {name}"
        choices.append({"key": key, "label": label})
    return choices


def _tier(body):
    return str(body.get("tier") or ("auto" if body.get("workspace") else "opus"))


def run(body: dict) -> tuple[int, dict]:
    """Answer or edit, then keep the exchange so the tray can show it again.

    `{"history": true, kind, ref, draft}` returns that tray's saved turns, and
    `{"clear_history": true, ...}` forgets them. Everything else is a question,
    an edit or an undo; the conversation so far is read from the store, so a
    follow-up after a reload still knows what was said.
    """
    if body.get("manual"):
        try:
            return _manual_draft(body)
        except ValueError as exc:
            return 409, {"error": str(exc)[:250]}
    if body.get("history"):
        return 200, {"turns": history(body.get("kind"), body.get("ref"), body.get("draft")),
                     "models": model_choices() if body.get("workspace") else []}
    if body.get("clear_history"):
        return 200, {"cleared": clear_history(body.get("kind"), body.get("ref"), body.get("draft"))}
    if body.get("undo"):
        token = str(body["undo"])
        try:
            code, reply = undo(token)
        except ValueError as exc:
            return 409, {"error": str(exc)[:250]}
        if code == 200:
            _mark_undone(token)
        return code, reply

    if not str(body.get("prior") or "").strip():
        past = history(body.get("kind"), body.get("ref"), body.get("draft"))
        if past:
            body = {**body, "prior": _prior_text(past)}
    tier = _tier(body)
    try:
        code, reply = _run(body)
    except Exception as exc:  # noqa: BLE001 - the tray must still show what happened
        code, reply = 500, {"error": f"{type(exc).__name__}: {exc}"}
    if not (code == 400 and not str(body.get("instruction") or "").strip()):
        try:
            reply = {**reply, "turn": _record(body, code, reply, tier)}
        except OSError:
            pass
    return code, reply


def _ask_or_answer(
    sys_prompt: str,
    u_prompt: str,
    model_id: str,
    images: list,
    ticket: dict,
    *,
    default_item_id: str | None = None,
    edit_predicate=None,
    reply_job=None,
    preview_only=False,
) -> tuple[dict | None, tuple[int, dict] | None]:
    """Run `_ask_json`, apply any `tick`, and return either `(parsed, None)` for an edit
    or `(None, (status, response))` for an error or answer."""
    if preview_only:
        u_prompt += ('\nAnswer only. Return "action":"answer" with no tick or edit fields, '
                     'even if the request discusses a change. Describe proposed edits in your answer.')
    ev_imgs = _auto_evidence_blocks(ticket, max_imgs=2) if not images else []
    board_before = _board_mtime()
    parsed, err = _ask_json(sys_prompt, u_prompt, model_id, images=images, extra_blocks=ev_imgs,
                            preview_only=preview_only)
    if err:
        return None, (502, {"error": err})
    if preview_only and (parsed.get("action") != "answer" or parsed.get("tick")):
        return None, (409, {"error": "The assistant proposed an edit. No changes were made. Ask again or enable board edits."})
    if parsed.get("tick") and _board_mtime() == board_before:
        _apply_tick(parsed.get("tick"), default_item_id=default_item_id)
    board_changed = _board_mtime() != board_before
    is_edit = edit_predicate(parsed) if edit_predicate else (parsed.get("action") != "answer")
    if preview_only and board_changed:
        return None, (409, {"error": "The board changed. Check the latest context and ask again."})
    if not is_edit:
        resp = _format_answer_response(parsed, ticket)
        # A preview belongs to this answer, never to the posted-message workflow.
        # Only offer a destination already recorded on the job or ticket.
        message = parsed.get("reply_text")
        if (reply_job and not board_changed and reply_job.get("state", "todo") == "todo"
                and not reply_job.get("hold") and isinstance(message, str) and message.strip()):
            destinations = [reply_job.get("link"), ticket.get("asana_url")]
            destinations.extend(t.get("url") for t in ticket.get("threads") or [] if isinstance(t, dict))
            link = parsed.get("reply_link")
            if not isinstance(link, str) or not link.startswith("https://"):
                link = ""
            resp["reply_preview"] = {"text": message.strip(),
                                     "link": link if link in destinations else ""}
        if board_changed:
            resp["reload"] = True
        return None, (200, resp)
    return parsed, None


def _validate_and_retry(
    b_fresh: dict,
    baseline_problems: set[str],
    u_prompt: str,
    sys_prompt: str,
    model_id: str,
    parsed: dict,
    fix_hint: str,
    apply_retry,
    err_prefix: str = "Blocked by check: ",
) -> tuple[dict, tuple[int, dict] | None]:
    new_problems = [p for p in _validate_candidate(b_fresh) if p not in baseline_problems]
    if not new_problems:
        return parsed, None
    fix_prompt = (
        f"{u_prompt}\n\nYour previous JSON failed these validation checks:\n"
        + "\n".join(f"- {p}" for p in new_problems)
        + f"\n{fix_hint}"
    )
    raw2, err2 = _call_llm(sys_prompt, fix_prompt, model_id, allow_tools=False)
    parsed2 = _parse_json_obj(raw2) if not err2 else None
    if parsed2 and apply_retry(parsed2):
        parsed = parsed2
        new_problems = [p for p in _validate_candidate(b_fresh) if p not in baseline_problems]
    if new_problems:
        return parsed, (422, {"error": err_prefix + "; ".join(new_problems[:2])})
    return parsed, None


def _commit_edit(b_fresh: dict, undo_snap: dict) -> str:
    keep.keep("quick-edit")
    B.save(b_fresh, require_current=True)
    undo_snap["after"] = _fingerprint(b_fresh, undo_snap)
    return _record_undo(undo_snap)


def _edit_draft(b: dict, req: dict) -> tuple[int, dict]:
    ref, draft_num = req["ref"], req["draft_num"]
    item_id = ref.partition(":")[2] if ":" in ref else ref
    ticket, item = B.by_id(b, item_id)
    if not ticket or not item:
        return 404, {"error": f"no job matching {ref}"}
    ds = B.drafts(item)
    if not (1 <= draft_num <= len(ds)):
        return 404, {"error": f"Draft {draft_num} does not exist on Job {item_id}"}
    d = ds[draft_num - 1]
    if not B.unsent(d) or item.get("state", "todo") not in ("todo", "hold"):
        return 409, {"error": "That draft is no longer open."}
    is_ja = B.is_ja(d)

    ctx = {
        "ticket": _ticket_context(ticket, b),
        "focused_job_id": item.get("id"),
        "focused_draft_number": draft_num,
        "focused_draft": d,
    }
    schema_note = (
        "{\n"
        '  "action": "edit" or "answer",\n'
        '  "summary": "When action==\'edit\': 1 short sentence saying what changed.",\n'
        + ('  "body_ruby": "Full updated Japanese text with {漢字|かんじ} readings (required when action==\'edit\')",\n' if is_ja else "")
        + '  "body_en": "Full updated English translation (when Japanese) or full English draft (required when action==\'edit\')",\n'
        + ANSWER_SCHEMA_FIELDS + "\n}"
    )
    u_prompt = (
        f"Context JSON:\n```json\n{json.dumps(ctx, ensure_ascii=False)}\n```\n\n"
        + (f"Earlier exchange in this box:\n{req['prior']}\n\n" if req["prior"] else "")
        + req["quote_block"]
        + _form_rule(_form_for(d))
        + f"Owner's request on Draft {draft_num}:\n{req['instruction']}\n\n"
        + "If the owner asks to revise, rewrite, shorten, soften, or change the draft, set `action` to `\"edit\"` and return the complete updated draft text. "
        + "If the owner is asking a question (e.g. 'what does this mean?', 'is this right?', 'explain', 'check facts'), set `action` to `\"answer\"`.\n"
        + f"Return ONLY valid JSON with this shape:\n{schema_note}"
    )
    parsed, early = _ask_or_answer(
        req["sys_prompt"], u_prompt, req["model_id"], req["images"], ticket,
        preview_only=req["read_only"],
        default_item_id=str(item_id),
    )
    if early is not None:
        return early

    b_fresh = B.load()
    if b_fresh != b:
        return 409, {"error": "The board changed during the revision. Check the latest ticket."}
    _, f_item = B.by_id(b_fresh, item_id)
    if not f_item:
        return 404, {"error": "job disappeared"}
    f_ds = B.drafts(f_item)
    if not (1 <= draft_num <= len(f_ds)):
        return 404, {"error": f"Draft {draft_num} disappeared"}
    f_d = f_ds[draft_num - 1]
    before_snap = {
        "body_ruby": f_d.get("body_ruby"),
        "body_en": f_d.get("body_en"),
        "body": f_d.get("body"),
        "language": f_d.get("language"),
    }

    if is_ja:
        new_ruby = _clean_em_dashes(str(parsed.get("body_ruby") or "").strip(), ja=True)
        new_en = _clean_em_dashes(str(parsed.get("body_en") or "").strip(), ja=False)
        if not new_ruby:
            return 502, {"error": "Model returned empty Japanese draft."}
        f_d["body_ruby"] = new_ruby
        f_d["language"] = "ja"
        if new_en or f_d.get("body_en"):
            f_d["body_en"] = new_en or f_d.get("body_en", "")
    else:
        new_en = _clean_em_dashes(str(parsed.get("body_en") or parsed.get("body_ruby") or "").strip(), ja=False)
        if not new_en:
            return 502, {"error": "Model returned empty draft."}
        if "body_en" in f_d or not f_d.get("body"):
            f_d["body_en"] = new_en
        else:
            f_d["body"] = new_en

    def _retry_draft(p2: dict) -> bool:
        if is_ja and p2.get("body_ruby"):
            f_d["body_ruby"] = _clean_em_dashes(str(p2["body_ruby"]).strip(), ja=True)
            if p2.get("body_en"):
                f_d["body_en"] = _clean_em_dashes(str(p2["body_en"]).strip(), ja=False)
            return True
        if not is_ja and p2.get("body_en"):
            f_d["body_en"] = _clean_em_dashes(str(p2["body_en"]).strip(), ja=False)
            return True
        return False

    parsed, blocked = _validate_and_retry(
        b_fresh, req["baseline_problems"], u_prompt, req["sys_prompt"], req["model_id"],
        parsed,
        "Fix every issue above and return ONLY the corrected JSON.",
        _retry_draft,
        err_prefix="Blocked by house-style check: ",
    )
    if blocked is not None:
        return blocked

    undo_id = _commit_edit(b_fresh, {
        "kind": "draft",
        "item_id": str(item_id),
        "draft_num": draft_num,
        "before": before_snap,
    })
    return 200, {
        "action": "edit",
        "summary": _clean_em_dashes(str(parsed.get("summary") or "Updated draft.").strip()),
        "undo_id": undo_id,
        **_render_draft_payload(b_fresh, str(item_id), draft_num),
    }


def _edit_script(b: dict, req: dict) -> tuple[int, dict]:
    ref = req["ref"]
    t_ref = ref.partition(":")[2] if ":" in ref else ref
    ticket = next((x for x in b.get("tickets", []) if str(x.get("ref")) == t_ref), None)
    if not ticket or not isinstance(ticket.get("prep"), dict):
        return 404, {"error": f"no speaking prep on {t_ref}"}
    ctx = _ticket_context(ticket, b)
    u_prompt = (
        f"Context JSON:\n```json\n{json.dumps(ctx, ensure_ascii=False)}\n```\n\n"
        + (f"Earlier exchange:\n{req['prior']}\n\n" if req["prior"] else "")
        + req["quote_block"]
        + f"Owner's request on speaking script for {t_ref}:\n{req['instruction']}\n\n"
        + "If the owner asks a question (e.g. what a line means, whether a claim is accurate, why we ask this), set `action` to `\"answer\"`. "
        + "If the owner asks to revise, simplify, shorten, or change what they say out loud, set `action` to `\"edit\"` and return the complete `script` list.\n"
        + "Return ONLY valid JSON:\n{\n"
        + '  "action": "edit" or "answer",\n'
        + '  "summary": "When action==\'edit\': 1 short sentence saying what changed",\n'
        + '  "script": [ { "heading": "現状", "heading_en": "Where it stands", "lines": [ { "ja_ruby": "...with {漢字|かんじ} readings...", "en": "...English..." } ] } ],\n'
        + ANSWER_SCHEMA_FIELDS + "\n}"
    )
    parsed, early = _ask_or_answer(
        req["sys_prompt"], u_prompt, req["model_id"], req["images"], ticket,
        preview_only=req["read_only"],
    )
    if early is not None:
        return early

    new_script = parsed.get("script")
    if not isinstance(new_script, list) or not new_script:
        return 502, {"error": "Model returned no speaking lines."}

    b_fresh = B.load()
    if b_fresh != b:
        return 409, {"error": "The board changed during the revision. Check the latest ticket."}
    f_t = next((x for x in b_fresh.get("tickets", []) if str(x.get("ref")) == t_ref), None)
    if not f_t or not isinstance(f_t.get("prep"), dict):
        return 404, {"error": "ticket prep disappeared"}
    before_script = copy.deepcopy(f_t["prep"].get("script") or [])
    f_t["prep"]["script"] = new_script

    def _retry_script(p2: dict) -> bool:
        if isinstance(p2.get("script"), list):
            f_t["prep"]["script"] = p2["script"]
            return True
        return False

    parsed, blocked = _validate_and_retry(
        b_fresh, req["baseline_problems"], u_prompt, req["sys_prompt"], req["model_id"],
        parsed,
        "Wrap every 3+ kanji compound and reading term in `{漢字|かんじ}` and remove any internal leak. Return ONLY valid JSON.",
        _retry_script,
    )
    if blocked is not None:
        return blocked

    undo_id = _commit_edit(b_fresh, {
        "kind": "script",
        "ticket_ref": t_ref,
        "before_script": before_script,
    })
    return 200, {
        "action": "edit",
        "summary": _clean_em_dashes(str(parsed.get("summary") or "Updated speaking lines.").strip()),
        "undo_id": undo_id,
        **_render_script_payload(b_fresh, t_ref),
    }


def _edit_ticket(b: dict, req: dict) -> tuple[int, dict]:
    ref = req["ref"]
    t_ref = ref.partition(":")[2] if ":" in ref else ref
    ticket = next((x for x in b.get("tickets", []) if str(x.get("ref")) == t_ref), None)
    if not ticket:
        return 404, {"error": f"no ticket matching {t_ref}"}
    ctx = _ticket_context(ticket, b)
    u_prompt = (
        f"Context JSON:\n```json\n{json.dumps(ctx, ensure_ascii=False)}\n```\n\n"
        + (f"Earlier exchange:\n{req['prior']}\n\n" if req["prior"] else "")
        + req["quote_block"]
        + f"Owner's question or request on ticket {t_ref}:\n{req['instruction']}\n\n"
        + "Default to `action: \"answer\"` unless the owner explicitly asks to rewrite/update the ticket's walkthrough (`explainer`). "
        + "When `action == \"edit\"`, return a complete, concrete, jargon-free `explainer` object (`badge`, `new_to_you`, `summary`, `why_say`, `flow` with `{step, who, where, detail}`, `journey`, `facts`, `if_asked`).\n"
        + "Return ONLY valid JSON:\n{\n"
        + '  "action": "answer" or "edit",\n'
        + '  "summary": "When action==\'edit\': 1 short sentence saying what changed",\n'
        + '  "explainer": { "badge": "...", "summary": "...", "why_say": "...", "flow": [{"step": "1. ...", "who": "You", "where": "PROD UI", "detail": "..."}], "journey": [...], "facts": [...], "if_asked": [...] },\n'
        + ANSWER_SCHEMA_FIELDS + "\n}"
    )
    parsed, early = _ask_or_answer(
        req["sys_prompt"], u_prompt, req["model_id"], req["images"], ticket,
        preview_only=req["read_only"],
        edit_predicate=lambda p: p.get("action") == "edit" and isinstance(p.get("explainer"), dict),
    )
    if early is not None:
        return early

    b_fresh = B.load()
    if b_fresh != b:
        return 409, {"error": "The board changed during the revision. Check the latest ticket."}
    f_t = next((x for x in b_fresh.get("tickets", []) if str(x.get("ref")) == t_ref), None)
    if not f_t:
        return 404, {"error": "ticket disappeared"}
    f_t.setdefault("prep", {})
    before_exp = copy.deepcopy(f_t["prep"].get("explainer"))
    f_t["prep"]["explainer"] = parsed["explainer"]

    def _retry_ticket(p2: dict) -> bool:
        if isinstance(p2.get("explainer"), dict):
            f_t["prep"]["explainer"] = p2["explainer"]
            return True
        return False

    parsed, blocked = _validate_and_retry(
        b_fresh, req["baseline_problems"], u_prompt, req["sys_prompt"], req["model_id"],
        parsed,
        "Fix every issue above (wrap 3+ kanji compounds and reading terms in `{漢字|かんじ}` on `say_ja` and remove any internal leak). Return ONLY valid JSON.",
        _retry_ticket,
    )
    if blocked is not None:
        return blocked

    undo_id = _commit_edit(b_fresh, {
        "kind": "ticket",
        "ticket_ref": t_ref,
        "before_explainer": before_exp,
    })
    return 200, {
        "action": "edit",
        "summary": _clean_em_dashes(str(parsed.get("summary") or f"Updated walkthrough on {t_ref}.").strip()),
        "undo_id": undo_id,
        "reload": True,
    }


def _edit_job(b: dict, req: dict) -> tuple[int, dict]:
    ref = req["ref"]
    item_id = ref.partition(":")[2] if ":" in ref else ref
    ticket, item = B.by_id(b, item_id)
    if not ticket or not item:
        return 404, {"error": f"no job matching {ref}"}
    preview_only = req.get("preview_only", False)
    if preview_only and (item.get("state", "todo") != "todo" or item.get("hold")):
        return 409, {"error": "Request a reply only for an active to-do."}
    ctx = {
        "ticket": _ticket_context(ticket, b),
        "focused_job_id": item.get("id"),
        "job_link": item.get("link"),
        "hold": item.get("hold"),
    }
    u_prompt = (
        f"Context JSON:\n```json\n{json.dumps(ctx, ensure_ascii=False)}\n```\n\n"
        + (f"Earlier exchange:\n{req['prior']}\n\n" if req["prior"] else "")
        + req["quote_block"]
        + f"Owner's request on Job {item_id}:\n{req['instruction']}\n\n"
    )
    if preview_only:
        u_prompt += (
            'Return JSON with "action":"answer" and "headline" explaining whether a reply is owed. '
            'Only when a reply is owed, include "reply_text" in the recipient’s language, with no '
            'commentary or placeholders. Include "reply_link" only for an exact verified URL from '
            'the context. Never change a job, post a message or return a tick.'
        )
    else:
        u_prompt += (
            "Default to `action: \"answer\"` when the owner asks a question or asks you to walk through how to do a step. "
            + "Set `action: \"edit\"` only when the owner asks to update/simplify `steps` or `where_it_stands` on the board.\n"
            + "Return ONLY valid JSON:\n{\n"
            + '  "action": "answer" or "edit",\n'
            + '  "summary": "When action==\'edit\': 1-sentence summary of what you edited",\n'
            + '  "where_it_stands": "Optional updated status string when action==\'edit\'",\n'
            + '  "steps": ["Optional updated list of actionable steps when action==\'edit\'"],\n'
            + '  "reply_text": "Only for a requested draft, action answer, when a reply is owed now. Check live evidence and holds first. Put only the paste-ready message in the recipient’s language here, no commentary, translation or placeholders. Otherwise omit and explain in the answer.",\n'
            + '  "reply_link": "For reply_text, the exact matching job_link, asana_url or thread URL from context. Omit if uncertain.",\n'
            + ANSWER_SCHEMA_FIELDS + "\n}"
        )
    parsed, early = _ask_or_answer(
        req["sys_prompt"], u_prompt, req["model_id"], req["images"], ticket,
        preview_only=req["read_only"],
        default_item_id=str(item_id),
        edit_predicate=lambda p: p.get("action") == "edit",
        reply_job=item,
    )
    if early is not None:
        return early

    b_fresh = B.load()
    if b_fresh != b:
        return 409, {"error": "The board changed during the revision. Check the latest ticket."}
    _, f_item = B.by_id(b_fresh, item_id)
    if not f_item:
        return 404, {"error": "job disappeared"}
    before_job = {
        "where_it_stands": copy.deepcopy(f_item.get("where_it_stands")),
        "steps": copy.deepcopy(f_item.get("steps")),
    }

    def _apply_job(p: dict) -> bool:
        if isinstance(p.get("where_it_stands"), str) and p["where_it_stands"].strip():
            f_item["where_it_stands"] = _clean_em_dashes(p["where_it_stands"].strip())
        if isinstance(p.get("steps"), list) and p["steps"]:
            f_item["steps"] = [_clean_em_dashes(str(s).strip()) for s in p["steps"] if str(s).strip()]
        return True

    _apply_job(parsed)
    parsed, blocked = _validate_and_retry(
        b_fresh, req["baseline_problems"], u_prompt, req["sys_prompt"], req["model_id"],
        parsed,
        "Fix every issue above and return ONLY the corrected JSON.",
        _apply_job,
    )
    if blocked is not None:
        return blocked

    undo_id = _commit_edit(b_fresh, {
        "kind": "job",
        "item_id": str(item_id),
        "before": before_job,
    })
    return 200, {
        "action": "edit",
        "summary": _clean_em_dashes(str(parsed.get("summary") or f"Updated Job {item_id}.").strip()),
        "undo_id": undo_id,
        "reload": True,
    }


_KIND_HANDLERS = {
    "draft": _edit_draft,
    "script": _edit_script,
    "ticket": _edit_ticket,
    "job": _edit_job,
}


def _run(body: dict) -> tuple[int, dict]:
    """Execute an inline AI question or surgical edit on `draft`, `script`, `ticket`, or `job`."""
    if body.get("undo"):
        return undo(str(body["undo"]))

    kind = str(body.get("kind") or "draft").strip()
    handler = _KIND_HANDLERS.get(kind)
    if handler is None:
        return 400, {"error": f"unknown quick-edit kind: {kind}"}

    ref = str(body.get("ref") or "").strip()
    instruction = str(body.get("instruction") or "").strip()
    quote = str(body.get("quote") or "").strip()
    prior = str(body.get("prior") or "").strip()
    images = body.get("images") if isinstance(body.get("images"), list) else []
    try:
        draft_num = int(body.get("draft") or 1)
    except (TypeError, ValueError):
        draft_num = 1

    if not instruction and not images:
        return 400, {"error": "type a question or instruction, or click a preset"}
    if not instruction and images:
        instruction = "Inspect the attached screenshot(s) against this item and tell me plainly what it shows and whether anything needs changing."

    model_id = review_models().get(_tier(body))
    if not model_id:
        return 400, {"error": "That model is no longer configured. Reopen Ask DANDORI to refresh the list."}

    b = B.load(track_base=False)
    if body.get("workspace"):
        import workspace_app
        if not body.get("deliveryRevision") or body["deliveryRevision"] != workspace_app.delivery_revision():
            return 409, {"error": "Reopen this ticket to review newer work."}
    # Answers never enter the save path. Avoid validating unrelated jobs.
    read_only = body.get("previewOnly") is True or body.get("answerOnly", bool(body.get("workspace"))) is not False
    baseline_problems = set() if read_only else set(_validate_candidate(b))

    try:
        profile_txt = settings.PROFILE.read_text(encoding="utf-8").strip()
    except OSError:
        profile_txt = ""

    preview_only = body.get("previewOnly") is True
    if preview_only and kind != "job":
        return 400, {"error": "Choose a job for a reply preview."}
    sys_prompt = ("Read evidence only. Never send or edit anything. "
                  + ("Prepare a reply for review." if preview_only else "Answer the question and cite evidence.")
                  + "\n" if read_only else (
            "You are DANDORI's senior inline assistant and surgical editor.\n"
            "You have live read-only access to ALL the same tools as DANDORI's refresher: Asana (`mcp__asana__*`), Slack (`mcp__slack__*`), Google Drive/Gmail/Calendar/Sheets (`mcp__google__*`), Notion (`mcp__notion__*`), Miro (when configured), the read-only replica DB (when configured), and local repo/codebase files (`Read`, `Grep`, `Glob`, `Bash`).\n"
            "- NEVER say you cannot see Asana, Slack, Drive, Notion, or the database after the last sweep: when the owner asks whether a comment was already posted, whether someone replied, or what the latest status is, CHECK THE LIVE SOURCE WITH YOUR TOOLS before answering.\n"
            "- Never send external messages (Asana, Slack, Notion, email). You MAY update DANDORI's own board status.\n"
            "- Status updates: if the owner tells you something, asks you to check something, or your live check shows a job's status has changed (for example: the draft was already posted in Asana or Slack, the task is finished, the ball moved to someone else, a reply arrived making it the owner's again, or the task is no longer needed), update the job's status right away. Either run `./core/tick.py` via `Bash` OR return the `tick` object in your JSON reply, and state clearly in your answer what you moved and why. Remember: posting a message that expects a reply moves the job to `waiting` (`-w <who>` or `--draft <k>`), while work where nothing comes back closes as `done`.\n"
    ))
    sys_prompt += (
        "Follow ALL house-style, domain, and confidentiality rules in the owner's profile below:\n"
        "- Never use em dashes (—) in any output.\n"
        "- Never include AI disclaimers such as '※AIを使って…' unless explicitly asked.\n"
        "- Client-facing lines must never contain story points, t-shirt sizes, queue positions, internal Asana URLs, KT numbers, 'CE', or Kraken engineer names.\n"
        + ("- Japanese `body_ruby`, `ja_ruby`, and `say_ja` lines MUST wrap kanji compounds above N3 as whole-word `{漢字|かんじ}` readings (never per-character).\n" if settings.readings() else "")
        + "- Technical drafts to Kraken engineers (CE/IE) follow ask-don't-propose.\n"
        + LINK_RULE
        + "- A draft posted as an Asana comment is read inside that ticket, under its title and earlier comments: never open by naming the ticket or restating its subject ('〇〇の件ですが', 'Regarding the X'), never retell an earlier comment there unless it is weeks old; open with the news. Keep (or add) the @mentions of the people who need to act or know. Slack and spoken lines still say what they are about.\n"
        "- When answering a question (`action == \"answer\"`), be pedagogical, concrete, and honest:\n"
        "  1. Active voice, <= 20 words per sentence, one idea per sentence, zero unexplained jargon.\n"
        "  2. Always name WHO acts (You, the client's owner, Kraken engineer) and WHERE (which screen, button, PDF box, or Slack canvas).\n"
        "  3. Check the ticket's `events`, `prepared.findings`, attached screenshots, and live Asana/Slack/Drive/Notion/DB sources when needed: if a draft or script line has a factual flaw or confusing wording (for instance mixing up a PDF notice setting with a price/discount calculation), say so plainly and populate `suggested_prompt` so the owner can fix it in one click!\n"
        "  4. Include `flow` (2-4 visual steps) whenever explaining a process, timeline, or multi-step sequence, and set `show_files: true` whenever seeing the ticket's screenshots helps.\n"
        "- After any tool calls, return ONLY valid JSON matching the requested schema, with no prose outside the JSON.\n\n"
        f"## Owner Profile\n{profile_txt[:15000]}"
    )

    quote_block = f"Selected excerpt the owner highlighted:\n> {quote}\n\n" if quote else ""
    req = {
        "ref": ref,
        "draft_num": draft_num,
        "instruction": instruction,
        "prior": prior,
        "images": images,
        "model_id": model_id,
        "sys_prompt": settings.worker_prompt(sys_prompt),
        "quote_block": quote_block,
        "baseline_problems": baseline_problems,
        "preview_only": preview_only,
        "read_only": read_only,
    }
    return handler(b, req)
