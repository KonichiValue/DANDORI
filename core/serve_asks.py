#!/usr/bin/env python3
"""Ask queue, `asks.json` store, prompt context assembly, and `/api/act` handler.

Extracted from `core/serve.py`. `core/serve.py` re-exports all public symbols
from this module for backwards compatibility.
"""

from __future__ import annotations

import base64
import json
import queue
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

import agent
import board
import io_util
import keep
import plugins
import render
import serve_agent
import settings

ROOT = settings.REPO
BOARD = settings.STATE_DIR / "board.json"
ASKS = settings.STATE_DIR / "asks.json"

ASK_WORKERS = 4
ASK_TIMEOUT_SECS = 420
FOLLOW_KEEP = 6
ASK_NOTE_CAP = 220
EARLIER_CAP = 360
PREPARED_KEEP = ("what", "conclusion", "built_at", "unanswered", "files")
PREPARED_SUMMARISE = ("table", "findings", "notes", "sources")

ask_queue: "queue.Queue[tuple[str, str, str, str, str]]" = queue.Queue()
asks_lock = threading.Lock()
_asks_cache_lock = threading.Lock()
_asks_cache: io_util.CachedJson | None = None

# Registered by `core/serve.py` so `/api/act` runs in-process `tick_from_page`.
_tick_hook: Callable[[dict], tuple[int, dict]] | None = None


def register_tick_handler(fn: Callable[[dict], tuple[int, dict]]) -> None:
    """Register the in-process tick callback from `serve.py`."""
    global _tick_hook
    _tick_hook = fn


def _board_path() -> Path:
    serve_mod = sys.modules.get("serve")
    if serve_mod is not None and hasattr(serve_mod, "BOARD"):
        return serve_mod.BOARD
    return BOARD


def _asks_path() -> Path:
    serve_mod = sys.modules.get("serve")
    if serve_mod is not None and hasattr(serve_mod, "ASKS"):
        return serve_mod.ASKS
    return ASKS


def _get_asks_cache(path: Path) -> io_util.CachedJson:
    global _asks_cache
    with _asks_cache_lock:
        if _asks_cache is None or _asks_cache.path != path:
            _asks_cache = io_util.CachedJson(path)
        return _asks_cache


def invalidate_asks_cache() -> None:
    with _asks_cache_lock:
        if _asks_cache is not None:
            _asks_cache.invalidate()


def ask_model() -> str:
    """Which model answers a question from a card."""
    return agent.model_for("ask")


def ask_model_ids() -> set[str]:
    """What the picker may send."""
    return {m for m, _, _ in agent.ask_models()}


def load_asks(copy_value: bool = True) -> list[dict]:
    """Every question asked from a card, and what came back.

    Backed by `io_util.CachedJson` so 2-second `/api/status` polls avoid
    re-reading and re-parsing `state/asks.json` when nothing changed.
    """
    path = _asks_path()
    data = _get_asks_cache(path).load(default={}, copy_value=copy_value)
    if not isinstance(data, dict):
        return []
    rows = data.get("asks")
    return rows if isinstance(rows, list) else []


def save_ask(row: dict) -> None:
    """Write one question, or the answer that arrives minutes later."""
    path = _asks_path()
    with asks_lock:
        rows = [r for r in load_asks() if r.get("id") != row.get("id")]
        rows.append(row)
        io_util.ensure_private_dir(path.parent)
        io_util.atomic_write_text(
            path,
            json.dumps({"asks": rows[-200:]}, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )
        invalidate_asks_cache()


def forget_ask(ident: str) -> int:
    """Throw one exchange away, and anything asked off the back of it."""
    path = _asks_path()
    with asks_lock:
        rows = load_asks()
        doomed = {ident}
        while True:
            more = {
                r.get("id") for r in rows if r.get("parent") in doomed and r.get("id")
            } - doomed
            if not more:
                break
            doomed |= more
        left = [r for r in rows if r.get("id") not in doomed]
        if len(left) == len(rows):
            return 0
        io_util.ensure_private_dir(path.parent)
        io_util.atomic_write_text(
            path,
            json.dumps({"asks": left}, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )
        invalidate_asks_cache()
        return len(rows) - len(left)


def clear_asks(ref: str = "") -> int:
    """Throw away one conversation, or every one when `ref` is empty."""
    path = _asks_path()
    with asks_lock:
        rows = load_asks()
        left = [
            r
            for r in rows
            if (ref and r.get("ref") != ref)
            or r.get("state") in ("queued", "running")
        ]
        if len(left) == len(rows):
            return 0
        io_util.ensure_private_dir(path.parent)
        io_util.atomic_write_text(
            path,
            json.dumps({"asks": left}, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )
        invalidate_asks_cache()
        return len(rows) - len(left)


def cancel_ask(ask_id: str) -> str:
    """Stop a question, whether it is running or still in the line."""
    with serve_agent.cancel_lock:
        serve_agent.cancelled.add(ask_id)
        proc = serve_agent.procs.get(ask_id)
    if proc is not None:
        try:
            proc.terminate()
        except OSError:
            pass
        return "stopped"
    row = next((r for r in load_asks() if r.get("id") == ask_id), None)
    if row and row.get("state") == "queued":
        row.update(state="cancelled", answer="You called this one off.")
        save_ask(row)
    return "dropped from the queue"


def ask_worker() -> None:
    """Drain the queue, one question at a time, for the life of the server."""
    while True:
        args = ask_queue.get()
        try:
            with serve_agent.cancel_lock:
                dead = args[0] in serve_agent.cancelled
            if dead:
                row = next((r for r in load_asks() if r.get("id") == args[0]), None)
                if row:
                    row.update(state="cancelled", answer="You called this one off.")
                    save_ask(row)
                continue
            run_ask(*args)
        except Exception as exc:  # noqa: BLE001
            row = next((r for r in load_asks() if r.get("id") == args[0]), None)
            if row:
                row.update(state="failed", answer=f"Could not run the question: {exc}")
                save_ask(row)
            serve_agent.set_job("failed", f"could not run the question: {exc}")
        finally:
            ask_queue.task_done()


def pending_asks() -> dict[str, str]:
    """Every question not yet answered, by id, so a card can find its own."""
    with serve_agent.cancel_lock:
        gone = set(serve_agent.cancelled)
    return {
        str(r.get("id")): str(r.get("state"))
        for r in load_asks(copy_value=False)
        if r.get("state") in ("queued", "running") and str(r.get("id")) not in gone
    }


def act_on(body: dict) -> tuple[int, dict]:
    """Make the move an answer proposed, now that the owner has pressed it."""
    ident = str(body.get("id", ""))
    n, verb, who = str(body.get("n", "")), str(body.get("verb", "")), str(body.get("who", ""))
    row = next((r for r in load_asks() if r.get("id") == ident), None)
    if not row or row.get("state") != "answered":
        return 404, {"error": "no such answer"}
    if row.get("acted_on"):
        return 409, {"error": row["acted_on"]}
    _, moves = render.proposed(row.get("answer", ""))
    if not any((m["n"], m["verb"], m["who"]) == (n, verb, who) for m in moves):
        return 400, {"error": "that answer did not propose this"}
    ticket, item = find_subject(row.get("ref", ""))
    mine = {str(item.get("id"))} if item else {
        str(i.get("id")) for i in ticket.get("items", [])
    }
    if n not in mine:
        return 400, {"error": f"{n} is not on this card"}
    tick_payload = {
        "n": n,
        "verb": verb,
        "who": who if verb == "waiting" else "",
        "note": who if verb == "dropped" else "",
    }
    if _tick_hook is not None:
        code, reply = _tick_hook(tick_payload)
        if code != 200:
            return code, reply
    else:
        import tick

        ok, err, _ = tick.apply_move(
            [n],
            waiting=who if verb == "waiting" else "",
            mine=(verb == "mine"),
            dropped=(verb == "dropped"),
            note=who if verb == "dropped" else "",
        )
        if not ok:
            return 500, {"error": err[-300:] or "tick failed"}
    said = {
        "done": f"Marked {n} done",
        "mine": f"{n} is yours again",
        "dropped": f"Dropped {n}",
        "waiting": f"{n} is with {who}",
    }[verb]
    row["acted_on"] = f"{said}, {datetime.now().strftime('%H:%M')}"
    save_ask(row)
    return 200, {"acted_on": row["acted_on"]}


def find_subject(ref: str) -> tuple[dict, dict]:
    """The ticket and item a question is about, from `item:8` or `ticket:<ref>`."""
    data = board.load(_board_path(), track_base=False)
    if ref == "board":
        return {"ref": "board", "title_en": "the whole desk", "items": []}, {}
    kind, _, which = ref.partition(":")
    for ticket in data.get("tickets", []):
        if kind == "ticket" and str(ticket.get("ref")) == which:
            return ticket, {}
        for item in ticket.get("items", []):
            if kind == "item" and str(item.get("id")) == which:
                return ticket, item
    return {}, {}


def board_context(question: str, extra: list[str] | None = None) -> str:
    """A question about the desk itself rather than one job on it."""
    data = board.load(_board_path(), track_base=False)
    lines = ["", "---", "", "The owner is asking about the desk as a whole, not one job."]
    for s in data.get("sessions", [])[:3]:
        lines.append(
            f"Session: {s.get('kind', '')} on {s.get('date', '')} at {s.get('at', '')}"
            f", {s.get('title') or s.get('name', '')}"
            + (" (not running)" if s.get("skipped") else "")
        )
    lines.append("")
    lines.append("Every open job, by ticket:")
    shut = {"done", "dropped"}
    for t in data.get("tickets", []):
        open_items = [i for i in t.get("items", []) if i.get("state") not in shut]
        if not open_items:
            continue
        lines.append(f"  {t.get('ref', '')} ({t.get('title_en', '')}):")
        for i in open_items:
            mins = i.get("est_minutes")
            waits = (i.get("waits_on") or {}).get("who", "")
            lines.append(
                f"    {i.get('id')}. [{i.get('state', 'todo')}] {i.get('title', '')}"
                + (f" ({mins} min)" if mins else "")
                + (f", waiting on {waits}" if waits else "")
                + (f", promised to {i['committed_to']}" if i.get("committed_to") else "")
            )
    for n in data.get("news", [])[:5]:
        lines.append(f"Around the owner: {n.get('topic', '')}, {n.get('what', '')}")
    lines += [
        "",
        f"`{settings.client_rel(_board_path())}` (via `./core/digest.py`) has all of it, including the drafts and prepared work,",
        "so read it rather than answering from these titles alone.",
    ]
    lines += extra or []
    lines += [
        "",
        "The owner's question:",
        "",
        question.strip(),
        "",
    ]
    return "\n".join(lines)


def chain_to(parent: str) -> list[dict]:
    """The exchange a follow-up is a follow-up to, and whatever it came off."""
    rows = {r.get("id"): r for r in load_asks(copy_value=False)}
    chain: list[dict] = []
    seen = set()
    at = parent
    while at and at in rows and at not in seen:
        seen.add(at)
        chain.append(rows[at])
        at = rows[at].get("parent")
    return list(reversed(chain))


def followed(chain: list[dict]) -> list[str]:
    if not chain:
        return []
    lines = [
        "",
        "The owner is following up on this, and the last exchange is the one they mean.",
        "Oldest first:",
    ]
    if len(chain) > FOLLOW_KEEP:
        lines.append(
            f"  ({len(chain) - FOLLOW_KEEP} earlier exchanges in this "
            f"conversation are left out; they are in {settings.client_rel(_asks_path())}.)"
        )
        chain = chain[-FOLLOW_KEEP:]
    for r in chain:
        lines += [f"  Q: {r.get('question', '')}", f"  A: {r.get('answer', '')}"]
    return lines


def trim_history(hist: list | None) -> list:
    """History with its note bodies capped."""
    out = []
    board_rel = settings.client_rel(_board_path())
    for h in hist or []:
        note = h.get("note", "")
        if isinstance(note, str) and len(note) > ASK_NOTE_CAP:
            note = note[:ASK_NOTE_CAP] + f" …(full text in {board_rel})"
        out.append({**h, "note": note})
    return out


def slim_prepared(prep: dict | None) -> dict | None:
    """Prepared work with the bulky evidence summarised, not spelled out."""
    if not prep:
        return prep
    slim = {k: v for k, v in prep.items() if k in PREPARED_KEEP}
    for k in PREPARED_SUMMARISE:
        v = prep.get(k)
        if isinstance(v, list) and v:
            slim[k] = f"{len(v)} {k} (run `./core/digest.py --item <id>` for full text)"
        elif isinstance(v, dict) and v:
            rows = v.get("rows")
            n = len(rows) if isinstance(rows, list) else len(v)
            slim[k] = f"{n}-row {k} (run `./core/digest.py --item <id>` for full text)"
    return slim


def ask_item(item: dict, full: bool) -> dict:
    """One item shaped for the prompt: whole for the clicked job, summarised beside it."""
    out = dict(item)
    if item.get("history"):
        out["history"] = trim_history(item["history"])
    if not full and item.get("prepared"):
        out["prepared"] = slim_prepared(item["prepared"])
    elif isinstance(item.get("prepared"), dict) and item["prepared"].get("earlier"):
        earlier = item["prepared"]["earlier"]
        out["prepared"] = dict(
            item["prepared"],
            earlier=(
                f"{len(earlier)} earlier entries cut by past rewrites "
                f"(full text in {settings.client_rel(_board_path())} under this item id)"
            ),
        )
    return out


def ask_context(ref: str, question: str, parent: str = "") -> str:
    """Everything the owner can see about the job, so they do not have to type it."""
    ticket, item = find_subject(ref)
    chain = chain_to(parent)
    if ref == "board":
        return board_context(question, followed(chain))
    lines = [
        "",
        "---",
        "",
        f"Ticket: {ticket.get('ref', '')}, {ticket.get('title_en', '')}",
        f"Asana: {ticket.get('asana_url') or 'no ticket raised yet'}",
        f"Where it stands: {ticket.get('where_it_stands', '')}",
    ]
    if ticket.get("threads"):
        lines.append("Threads on this ticket:")
        for th in ticket["threads"]:
            lines.append(
                f"  - {th.get('label', '')} ({th.get('where', '')}): {th.get('url', '')}"
            )
    if item:
        lines += [
            "",
            f"The owner is asking about item {item.get('id')}: {item.get('title', '')}",
            "",
            "The item, verbatim from the board:",
            "```json",
            json.dumps(ask_item(item, full=True), ensure_ascii=False, indent=2),
            "```",
        ]
    else:
        shut = {"done", "dropped"}
        items = ticket.get("items", [])
        live_items = [ask_item(i, full=False) for i in items if i.get("state") not in shut]
        lines += [
            "",
            "The owner is asking about the ticket as a whole. Its open items "
            "(prepared findings summarised; run `./core/digest.py --item <id>` for the full text):",
            "```json",
            json.dumps(live_items, ensure_ascii=False, indent=2),
            "```",
        ]
        closed = [i for i in items if i.get("state") in shut]
        if closed:
            lines.append("")
            lines.append("Already closed on this ticket, for context only:")
            for i in closed:
                lines.append(f"  {i.get('id')}. [{i.get('state')}] {i.get('title', '')}")
        if ticket.get("prep"):
            data = board.load(_board_path(), track_base=False)
            script = data.get("script") or {}
            for s in data.get("sessions", []):
                if s.get("date") == script.get("for_date"):
                    lines.append(
                        f"The script on the board is for the {s.get('kind', '')} on "
                        f"{s.get('date', '')}, {s.get('title') or s.get('name', '')}."
                    )
                    break
            lines += [
                "",
                "What the owner says about it at that session, the `prep` block verbatim:",
                "```json",
                json.dumps(ticket["prep"], ensure_ascii=False, indent=2),
                "```",
            ]
    above = {r.get("id") for r in chain}
    earlier = [
        r
        for r in load_asks(copy_value=False)
        if r.get("ref") == ref and r.get("answer") and r.get("id") not in above
    ]
    if earlier:
        lines += ["", "Already asked about this, oldest first (answers cut short):"]
        for r in earlier[-3:]:
            a = " ".join(str(r.get("answer", "")).split())
            if len(a) > EARLIER_CAP:
                a = a[:EARLIER_CAP] + " …"
            lines += [f"  Q: {r.get('question', '')}", f"  A: {a}"]
    lines += followed(chain)

    acct_pat = plugins.account_pattern()
    scan_blob = f"{question} " + (
        json.dumps(
            {
                "title": item.get("title"),
                "where_it_stands": item.get("where_it_stands"),
                "steps": item.get("steps"),
            },
            ensure_ascii=False,
        )
        if item
        else f"{ticket.get('title_en', '')} {ticket.get('where_it_stands', '')}"
    )
    accts = list(dict.fromkeys(m.group(0).upper() for m in acct_pat.finditer(scan_blob)))[:3]
    if accts:
        is_test = bool(re.search(r"\btest\b|テスト環境", question, re.I))
        diag = plugins.account_context(accts, test=is_test)
        if diag:
            lines += [
                "",
                "Automatic account diagnostic from the local client plugin (all billing layers + live code rules):",
                "",
                diag,
            ]

    if question.strip():
        lines += ["", "The owner's question:", "", question.strip(), ""]
    return "\n".join(lines)


def _save_ask_images(ask_id: str, raw_images: list) -> list[str]:
    """Decode up to 4 pasted/dropped images into `tmp/ask-images/` and return relative paths."""
    saved: list[str] = []
    if not isinstance(raw_images, list):
        return saved
    out_dir = io_util.ensure_private_dir(settings.TMP_DIR / "ask-images")
    allowed_exts = {"png": ".png", "jpeg": ".jpg", "jpg": ".jpg", "webp": ".webp", "gif": ".gif"}
    for idx, entry in enumerate(raw_images[:4], 1):
        if not isinstance(entry, dict):
            continue
        data_url = str(entry.get("data") or "")
        m = re.match(r"^data:image/(png|jpeg|jpg|webp|gif);base64,([A-Za-z0-9+/=\s]+)$", data_url)
        if not m:
            continue
        ext = allowed_exts.get(m.group(1), ".png")
        try:
            raw = base64.b64decode(m.group(2), validate=False)
        except Exception:  # noqa: BLE001
            continue
        if not raw or len(raw) > 5 * 1024 * 1024:
            continue
        dest = out_dir / f"{ask_id}-{idx}{ext}"
        io_util.atomic_write_bytes(dest, raw, mode=0o600)
        try:
            saved.append(str(dest.relative_to(ROOT)))
        except ValueError:
            saved.append(str(dest))
    return saved


def run_ask(
    ask_id: str,
    ref: str,
    question: str,
    parent: str = "",
    chosen: str = "",
) -> None:
    """One question, answered against the board and pinned back onto the card."""
    row = next((r for r in load_asks() if r.get("id") == ask_id), None) or {
        "id": ask_id,
        "ref": ref,
        "question": question.strip(),
        "asked_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    if parent:
        row["parent"] = parent
    row["state"] = "running"
    save_ask(row)
    keep.keep("ask")
    prompt = settings.PROMPTS / "ask.md"
    if not prompt.exists():
        row.update(state="failed", answer="core/prompts/ask.md is missing.")
        save_ask(row)
        serve_agent.ask_job("failed", "core/prompts/ask.md is missing")
        return
    left, message = serve_agent.blockers()
    if left:
        row.update(state="failed", answer=message)
        save_ask(row)
        serve_agent.ask_job("needs_login", message + serve_agent.login_hint(left))
        return
    with serve_agent.cancel_lock:
        if ask_id in serve_agent.cancelled:
            row.update(state="cancelled", answer="You called this one off.")
            save_ask(row)
            return
        serve_agent.asks_running += 1

    which = ref.replace("item:", "job ").replace("ticket:", "")
    serve_agent.ask_job("running", f"Thinking about {which}")
    model = chosen if chosen in ask_model_ids() else ask_model()
    row["model"] = model
    save_ask(row)
    kind = agent.pick()
    if kind is None:
        message = agent.blockers(None)[1]
        row.update(state="failed", answer=message)
        save_ask(row)
        serve_agent.ask_job("failed", message)
        with serve_agent.cancel_lock:
            serve_agent.asks_running -= 1
        return
    cmd = kind.command(model, effort=agent.effort_for("ask"), job="ask")
    log = settings.LOGS_DIR / f"ask-{datetime.now():%Y-%m-%d}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    try:
        img_note = ""
        if row.get("images"):
            img_lines = [f"- `{ROOT / p}`" for p in row["images"]]
            img_note = (
                "\n\nAttached screenshot(s) from the owner (inspect with `Read` before answering):\n"
                + "\n".join(img_lines)
                + "\n"
            )
        payload = settings.prompt(prompt) + ask_context(ref, question + img_note, parent)
        waits = list(serve_agent.RECONNECT_WAITS)
        refetches = serve_agent.KEY_REFETCHES
        while True:
            ran = serve_agent.run_stream(cmd, payload, ASK_TIMEOUT_SECS, key=ask_id, kind=kind)
            with serve_agent.cancel_lock:
                called_off = ask_id in serve_agent.cancelled
            if (
                not called_off
                and refetches
                and not ran.calls
                and serve_agent.key_refused(ran)
                and kind.wait_for_credential(
                    say=lambda m: serve_agent.ask_job("signing_in", m),
                    fresh=True,
                )
            ):
                refetches -= 1
                serve_agent.ask_job("running", f"Fetched the model key again. Asking {which} again")
                continue
            if called_off or not waits or not serve_agent.connection_lost(ran):
                break
            wait = waits.pop(0)
            serve_agent.ask_job(
                "running",
                f"The connection to the model dropped. Trying {which} again in {wait}s",
            )
            for _ in range(wait):
                with serve_agent.cancel_lock:
                    if ask_id in serve_agent.cancelled:
                        break
                time.sleep(1)
        if called_off:
            row.update(state="cancelled", answer="You called this one off.")
            save_ask(row)
            serve_agent.ask_job("idle", "Cancelled")
            return
        if ran.code is None:
            if ran.stalled:
                msg = (
                    "The agent started but produced nothing, so its session has "
                    "most likely lapsed. Press Log in to re-authenticate, then "
                    "press Send to try again."
                )
            else:
                msg = "The question ran past seven minutes and was stopped."
            row.update(state="failed", answer=msg)
            save_ask(row)
            serve_agent.ask_job("failed", msg)
            return
        answer, took = ran.text, ran.took
        with log.open("a", encoding="utf-8") as fh:
            fh.write(
                f"\n=== {datetime.now():%H:%M:%S} {ref} on {kind.name}/{model}, "
                f"{took}s, {ran.calls} tool calls ===\n{question}\n\n{answer}\n"
            )
        if serve_agent.connection_lost(ran):
            row.update(state="failed", answer=serve_agent.CONNECTION_NOTE)
            save_ask(row)
            serve_agent.ask_job("failed", "could not reach the model; check Zscaler, then press Send")
            return
        if serve_agent.key_refused(ran):
            msg = serve_agent.KEY_NOTE.format(why=serve_agent.refused_why(ran)) + " Then press Send again."
            row.update(state="failed", answer=msg)
            save_ask(row)
            serve_agent.ask_job("needs_login", msg)
            return
        if ran.code != 0 or not answer:
            why = ran.noise.strip().splitlines()[-1][:300] if ran.noise.strip() else ""
            row.update(
                state="failed",
                answer=answer
                or (
                    f"{kind.name} exited {ran.code} without answering"
                    + (f": {why}" if why else ".")
                ),
            )
            save_ask(row)
            serve_agent.ask_job("failed", f"the question came back empty. See {log.name}")
            return
        row.update(state="answered", answer=answer, took_secs=took, model=model)
        save_ask(row)
        serve_agent.ask_job("done", f"Answered in {took}s")
    except (OSError, ValueError) as exc:
        row.update(state="failed", answer=f"Could not run the question: {exc}")
        save_ask(row)
        serve_agent.ask_job("failed", f"could not run the question: {exc}")
    finally:
        with serve_agent.cancel_lock:
            serve_agent.asks_running -= 1
        serve_agent.clear_live(ask_id)
