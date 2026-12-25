#!/usr/bin/env python3
"""Everything that can be checked without a person looking at the page.

Most of what goes wrong here is not a bug in the logic. It is a shape: a field
holding a dict where every reader expects a string, a promise chain with no
`.catch()`, a renderer that throws halfway down a card. Those are cheap to catch
and expensive to find by reloading the page and squinting.

This is the gate to run after editing anything in this repo, and it is fast
enough that there is no reason not to. It never writes.

    ./check.py            everything
    ./check.py --quiet     one line per section, for a hook

What it does not check is whether the words are right. That still needs reading.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

CORE = Path(__file__).resolve().parent
sys.path.insert(0, str(CORE))

import audit  # noqa: E402
import board as B  # noqa: E402
import plugins  # noqa: E402
import settings  # noqa: E402

ROOT = settings.REPO


class Result:
    def __init__(self) -> None:
        self.sections: list[tuple[str, list[str]]] = []

    def add(self, name: str, problems: list[str]) -> None:
        self.sections.append((name, problems))

    @property
    def total(self) -> int:
        return sum(len(p) for _, p in self.sections)


EMPTY_BOARD = {"version": 1, "checked_at": "", "next_id": 1, "tickets": []}
_BOARD: dict = {}


def board() -> dict:
    """The board every check reads, loaded once.

    A fresh clone has no `state/board.json`, and a board created but never
    filled may be an empty file. Both are an empty board here, and the first
    section says so as a note: a desk nobody has swept yet is not a broken one.
    A board that holds text that will not parse is a real fault, and
    `board_shape` reports it.
    """
    if "data" not in _BOARD:
        error = ""
        try:
            text = B.BOARD.read_text(encoding="utf-8") if B.BOARD.exists() else ""
        except OSError as exc:
            text, error = "", f"state/board.json could not be read: {exc}"
        data = dict(EMPTY_BOARD, tickets=[])
        if text.strip():
            try:
                data = B.load()
            except ValueError as exc:
                error = f"state/board.json does not parse: {exc}"
        _BOARD.update(data=data, error=error, empty=not text.strip())
    return _BOARD["data"]


def setup_state() -> list[str]:
    """What is missing because this desk is new, rather than broken.

    Every check below still runs: against neutral defaults with no
    `config.json`, and against an empty board with no `state/board.json`. These
    lines only say which of those it was, so a pass on a fresh clone is not
    read as a pass on a real board.
    """
    notes = []
    if not settings.CONFIG.exists():
        notes.append("no config.json yet, so every check ran on neutral defaults. "
                     f"Open the setup page (`{settings.command()} setup`) to answer the setup questions.")
    elif not settings.conf():
        notes.append("config.json is empty or does not parse, so every check ran on neutral defaults.")
    if not settings.PROFILE.exists():
        notes.append(f"no {settings.client_rel(settings.PROFILE)} yet, so a headless run gets no house style. The setup page starts it.")
    board()
    if _BOARD.get("empty"):
        state = "is empty" if B.BOARD.exists() else "does not exist yet"
        notes.append(f"state/board.json {state}, so the pages were rendered from an empty "
                     f"board. `{settings.command()} refresh` fills it.")
    try:
        import calendar_sync

        if not calendar_sync.STORE.exists():
            notes.append("state/calendar.json has not been read yet, so the week strip "
                         "shows no meetings. The server reads it in working hours.")
    except Exception as exc:  # the renderers report a broken import loudly
        notes.append(f"could not ask calendar_sync where the calendar is: {exc}")
    return notes


def python_parses() -> list[str]:
    """Every module still parses. The cheapest possible check, and it has caught
    a truncated edit more than once."""
    bad = []
    paths = (
        sorted(settings.CORE.glob("*.py"))
        + sorted(settings.SCRIPTS.glob("*.py"))
        + sorted(settings.PACKAGING.glob("*.py"))
        + (sorted(settings.CLIENT_DIR.glob("*.py")) if settings.CLIENT_DIR.exists() else [])
        + (sorted(settings.CLIENT_SCRIPTS_DIR.glob("*.py")) if settings.CLIENT_SCRIPTS_DIR.exists() else [])
    )
    for path in paths:
        try:
            ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            bad.append(f"{settings.client_rel(path)}:{exc.lineno}: {exc.msg}")
    return bad


def javascript_parses() -> list[str]:
    """The scripts, through a real parser.

    This is the check that could not exist while the JavaScript lived inside
    Python string literals, and it is the one that would have caught the polling
    bug that left a card spinning with its answer already written to disk.
    """
    node = shutil.which("node")
    if not node:
        return ["node is not installed, so the JavaScript went unchecked"]
    bad = []
    for path in sorted(settings.STATIC.glob("*.js")):
        done = subprocess.run(
            [node, "--check", str(path)], capture_output=True, text=True, check=False
        )
        if done.returncode != 0:
            first = (done.stderr or "").strip().splitlines()
            bad.append(f"{settings.client_rel(path)}: {first[0] if first else 'failed'}")
    app_html = settings.STATIC / "mcp_app.html"
    if app_html.exists():
        m = re.search(r"<script>([\s\S]+?)</script>", app_html.read_text(encoding="utf-8"))
        if m:
            done = subprocess.run(
                [node, "--input-type=commonjs", "--check"],
                input=m.group(1), capture_output=True, text=True, check=False,
            )
            if done.returncode != 0:
                first = (done.stderr or "").strip().splitlines()
                bad.append(f"core/static/mcp_app.html: {first[0] if first else 'failed'}")
    return bad


def chain_end(text: str, start: int) -> int:
    """Where the call chain beginning at `start` finishes.

    Walked rather than pattern-matched, because a `.then()` body is full of its
    own semicolons and parentheses, and the first version of this check stopped at
    the first `;\\n` inside a callback and reported two chains as uncaught that
    both ended in `.catch()`. A check that cries wolf is worse than no check: the
    owner stops reading it, and the real one goes past them with the rest.
    """
    depth, at, size = 0, text.index("(", start), len(text)
    quote = ""
    while at < size:
        char = text[at]
        if quote:
            if char == "\\":
                at += 2
                continue
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                # One call closed. If another link follows, keep going.
                nxt = at + 1
                while nxt < size and text[nxt].isspace():
                    nxt += 1
                word = re.match(r"\.(then|catch|finally)\s*\(", text[nxt:])
                if word:
                    at = nxt + word.end() - 1
                    depth = 0
                    continue
                return at + 1
        at += 1
    return size


def promises_are_caught() -> list[str]:
    """A `fetch` whose chain never handles a rejection.

    One dropped request used to kill the status loop for good, and the card spun
    until the owner reloaded the page with the answer already written to disk. No parser
    sees that, and it is the single most likely thing to go wrong in this file, so
    it gets its own check.
    """
    bad = []
    for path in sorted(settings.STATIC.glob("*.js")):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"\bfetch\(", text):
            chain = text[match.start() : chain_end(text, match.start())]
            if ".catch(" in chain:
                continue
            bad.append(
                f"{settings.client_rel(path)}:{text[: match.start()].count(chr(10)) + 1}: "
                f"fetch with no .catch(), so a dropped request fails silently."
            )
    return bad


def font_shorthands_hold() -> list[str]:
    """A `font:` shorthand the browser will throw away.

    `font:700 11px/1 inherit` reads as if it keeps the family, but `inherit` is
    not allowed inside the shorthand, so the whole declaration is dropped and the
    label quietly renders as 15.5px body text. Twenty-six of them did, which is
    why the milestone numbers sat off-centre. Use `var(--font)` for the family.
    """
    bad = []
    for path in sorted(settings.STATIC.glob("*.css")):
        # Comments are blanked rather than removed so line numbers still hold.
        text = re.sub(
            r"/\*.*?\*/",
            lambda m: re.sub(r"[^\n]", " ", m.group(0)),
            path.read_text(encoding="utf-8"),
            flags=re.S,
        )
        for match in re.finditer(r"(?<![\w-])font:([^;}]*)", text):
            value = match.group(1).strip()
            if value != "inherit" and re.search(r"\b(inherit|initial|unset)\b", value):
                line = text[: match.start()].count(chr(10)) + 1
                bad.append(f"{settings.client_rel(path)}:{line}: font:{value}")
    return bad


def desk_guards_hold() -> list[str]:
    """Exercise the real desk script against a stub browser with no external access."""
    node = shutil.which("node")
    if not node:
        return []
    errors = []
    for test in ("reload.js", "handoff.js", "workspace_ui.js", "ticket_ui.js"):
        done = subprocess.run(
            [node, str(ROOT / "tests" / test)],
            capture_output=True, text=True, check=False, cwd=ROOT,
        )
        if done.returncode:
            details = [line.strip() for line in (done.stdout + done.stderr).splitlines() if "FAIL" in line]
            errors.extend(details or [f"tests/{test} failed"])
    return errors


def local_server_stays_local() -> list[str]:
    """The page server cannot be opened to another device on the network."""
    done = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "local_only.py")],
        capture_output=True, text=True, check=False, cwd=ROOT,
    )
    for line in done.stdout.splitlines():
        if line.startswith("SKIP: "):
            print(line, file=sys.stderr)
    if done.returncode == 0:
        return []
    return [
        line.removeprefix("FAIL: ").strip()
        for line in (done.stdout + done.stderr).splitlines()
        if line.startswith("FAIL:")
    ] or ["tests/local_only.py failed"]


def scout_delta_holds() -> list[str]:
    """The background scout misses no source and never re-triggers on swept data."""
    done = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "scout_delta.py")],
        capture_output=True, text=True, check=False, cwd=ROOT,
    )
    if done.returncode == 0:
        return []
    return [
        line.removeprefix("FAIL: ").strip()
        for line in (done.stdout + done.stderr).splitlines()
        if line.startswith("FAIL:")
    ] or ["tests/scout_delta.py failed"]


def board_updates_hold() -> list[str]:
    bad = []
    for name in ("board_duplicates.py", "posted_sync.py"):
        done = subprocess.run(
            [sys.executable, str(ROOT / "tests" / name)],
            capture_output=True, text=True, check=False, cwd=ROOT,
        )
        if done.returncode:
            bad.append(f"{name}: {(done.stderr or done.stdout)[-600:]}")
    return bad


def installer_setup_holds() -> list[str]:
    """Installer scripts, setup validation, launchd safety, and `/setup` security hold."""
    done = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "installer_setup.py")],
        capture_output=True, text=True, check=False, cwd=ROOT,
    )
    for line in done.stdout.splitlines():
        if line.startswith("SKIP: "):
            print(line, file=sys.stderr)
    if done.returncode == 0:
        return []
    return [
        line.removeprefix("FAIL: ").strip()
        for line in (done.stdout + done.stderr).splitlines()
        if line.startswith("FAIL:")
    ] or ["tests/installer_setup.py failed"]


def core_invariants_hold() -> list[str]:
    """Security boundaries, safe I/O primitives, and path/quoting guards hold."""
    done = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "core_invariants.py")],
        capture_output=True, text=True, check=False, cwd=ROOT,
    )
    if done.returncode == 0:
        return []
    return [
        line.removeprefix("FAIL: ").strip()
        for line in (done.stdout + done.stderr).splitlines()
        if line.startswith("FAIL:")
    ] or ["tests/core_invariants.py failed"]


def render_security_holds() -> list[str]:
    """Renderer XSS/URL escaping and single-pass formatting invariants hold."""
    done = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "render_security.py")],
        capture_output=True, text=True, check=False, cwd=ROOT,
    )
    if done.returncode == 0:
        return []
    return [
        line.removeprefix("FAIL: ").strip()
        for line in (done.stdout + done.stderr).splitlines()
        if line.startswith("FAIL:")
    ] or ["tests/render_security.py failed"]


def _render_board_pair(
    data: dict,
    render,
    render_desk,
    render_desk_md,
    label: str = "",
) -> list[str]:
    import copy

    prefix = f"[{label}] " if label else ""
    dup_gloss_re = re.compile(r"(\([^()\n<>]{2,80}\))\s+\1")
    bad: list[str] = []
    for name, fn in (("output/desk.html", render_desk.render),
                     ("output/desk.md", render_desk_md.render)):
        try:
            glossed = render.apply_glossary(copy.deepcopy(data))
            text = fn(glossed)
            # An empty board legitimately draws a short desk.md: a heading and
            # nothing to list. The floor only means something with tickets in it.
            if len(text) < 1000 and (data.get("tickets") or name.endswith(".html")):
                bad.append(f"{prefix}{name} rendered only {len(text)} bytes, which is empty")
            m_dup = dup_gloss_re.search(text)
            if m_dup:
                bad.append(f"{prefix}{name} contains repeated parenthetical gloss {m_dup.group(0)!r}")
            if name == "output/desk.html":
                linked_jobs = set(re.findall(r'data-job-link="(\d+)"', text))
                rendered_jobs = set(re.findall(r'data-job="(\d+)"', text))
                for missing_id in sorted(linked_jobs - rendered_jobs, key=int):
                    bad.append(
                        f"{prefix}output/desk.html links to job {missing_id} (data-job-link) "
                        f"but no [data-job=\"{missing_id}\"] card exists in the DOM"
                    )
                linked_tickets = set(re.findall(r'href="#(t-[0-9A-Za-z]+)"', text))
                rendered_tickets = set(re.findall(r'id="(t-[0-9A-Za-z]+)"', text))
                for missing_t in sorted(linked_tickets - rendered_tickets):
                    bad.append(
                        f"{prefix}output/desk.html links to #{missing_t} but no ticket card with "
                        f"id=\"{missing_t}\" exists in the DOM"
                    )
        except Exception as exc:
            bad.append(f"{prefix}{name} threw {type(exc).__name__}: {exc}")
    return bad


def pages_render() -> list[str]:
    """Both pages come out of the real glossed board without throwing or repeating glosses.

    A renderer that dies on one field takes the whole page with it, so this is
    the difference between finding out here and finding out in front of the owner.
    On a fresh clone the active board is empty, so we also verify full rendering
    and week-strip coverage against `core/setup/sample-board.json`.
    """
    try:
        import render
        import render_desk
        import render_desk_md
    except Exception as exc:  # an import error is a real failure here
        return [f"could not import the renderers: {type(exc).__name__}: {exc}"]
    data = board()
    bad = _render_board_pair(data, render, render_desk, render_desk_md)

    sample_path = settings.SETUP_DIR / "sample-board.json"
    if sample_path.is_file():
        try:
            sample = json.loads(sample_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            bad.append(f"sample-board.json could not be read: {exc}")
        else:
            bad.extend(_render_board_pair(sample, render, render_desk, render_desk_md, label="sample-board.json"))
            bad.extend(_week_shows_the_work_for(sample, label="sample-board.json"))

    # The setup page is the first thing a new owner sees, and it draws from
    # config.json rather than the board, so an empty one and this one both.
    try:
        import render_setup
        for cfg in ({}, None):
            text = render_setup.render(cfg)
            if "__DESK_KEY__" not in text or 'id="answers"' not in text:
                bad.append("/setup rendered without its form or its key slot")
    except Exception as exc:
        bad.append(f"/setup threw {type(exc).__name__}: {exc}")
    return bad


def _week_shows_the_work_for(data: dict, label: str = "") -> list[str]:
    try:
        import render_desk
        import render_week
        from render import item_state, next_live, when_tag
    except Exception as exc:
        return [f"could not import the renderers: {exc}"]
    prefix = f"[{label}] " if label else ""
    tickets = data.get("tickets", [])
    soon = next_live(data)
    mine = []
    for ticket in tickets:
        for item in ticket.get("items", []):
            state = item_state(item)
            if state["closed"]:
                continue
            if when_tag(item, state, soon)[0] == "Do now":
                mine.append((str(item.get("id")), item.get("title", "")))
    if not mine:
        return []
    refs = {t.get("ref", ""): render_desk.anchor(t.get("ref", "")) for t in tickets}
    drawn = set(
        re.findall(r'class="wd-n">(\d+)<', render_week.render(data, tickets, refs))
    )
    return [
        f'{prefix}job {ident} ("{title[:40]}") is Do now but has no place on the week '
        f"strip, so the calendar does not show work the owner could start today"
        for ident, title in mine
        if ident not in drawn
    ]


def week_shows_the_work() -> list[str]:
    """Every job the owner could start today is drawn on the week strip.

    The strip is what the owner plans against, and its first version read only
    `waits_on.chase_on`, which is the field for work sitting with *somebody
    else*. The owner's own jobs carry no date at all, so a calendar meant to
    answer "what am I doing this week" showed five of other people's chases and
    none of the owner's four jobs.

    So this asserts the thing that was wrong: anything the desk labels "Do now"
    has a column on the strip. It also catches the subtler version, where the
    owner's work is filed correctly but folded into "and 2 more" behind somebody
    else's chases.
    """
    return _week_shows_the_work_for(board())


def themes_keep_the_text() -> list[str]:
    """No theme may move the text ramp, and every theme must move a surface.

    Both halves have already broken once. The first themes tinted only a wash
    behind the cards and left `--card` white, so picking one changed almost
    nothing you could see. The obvious overcorrection is a theme that recolours
    the type, which on a page read an hour before the owner speaks to the client
    is the worse bug of the two.

    So: a theme block may not set `--ink`, `--mut` or `--soft`, and must set at
    least one of `--page` or `--card`. `yoru` is the exception on the first half
    and says so, because a dark page needs its own ink to keep the contrast.
    """
    # Every stylesheet, not just base.css: the Kraken theme lives in its own
    # file because it carries the logo as data.
    css = "".join(
        p.read_text(encoding="utf-8") for p in sorted(settings.STATIC.glob("*.css"))
    )
    bad = []
    # Every declaration block belonging to each theme, gathered by name, because
    # a theme is allowed more than one (the standup view gets its own).
    blocks: dict[str, str] = {}
    for match in re.finditer(r'body\[data-theme="(\w+)"\][^{:]*\{([^}]*)\}', css):
        blocks[match.group(1)] = blocks.get(match.group(1), "") + match.group(2)
    for name, body in sorted(blocks.items()):
        if name != "yoru":
            for var in ("--ink", "--mut", "--soft"):
                if f"{var}:" in body:
                    bad.append(
                        f"theme {name} sets {var}, which changes how readable "
                        "the page is. A theme may only move surfaces."
                    )
        if "--page:" not in body and "--card:" not in body:
            bad.append(
                f"theme {name} sets neither --page nor --card, so choosing it "
                "would not visibly change anything"
            )
    seen = set(blocks)
    # The picker and the stylesheet have to agree, or a theme is offered that
    # does nothing, or exists and cannot be chosen.
    try:
        import render_dialogs

        offered = {k for k, _, _ in render_dialogs.THEMES} - {"plain"}
    except Exception as exc:
        return bad + [f"could not read the theme list: {exc}"]
    for name in sorted(offered - seen):
        bad.append(f"Settings offers {name}, but no stylesheet styles it")
    for name in sorted(seen - offered):
        bad.append(f"static/ styles {name}, but Settings never offers it")
    return bad


RUBY = re.compile(r"\{([^|{}]+)\|([^|{}]+)\}")
# A run of CJK ideographs: the characters a reading is written over.
KANJI_RUN = re.compile(r"[一-鿿]+")


def plain_runs() -> set[str]:
    """Runs of three or more ideographs the owner reads without a reading.

    From `language.plain_runs` in config.json. Kept deliberately tiny: almost
    everything that long in a client's working vocabulary is a compound that
    wants a reading, and a spurious flag only ever pushes the writer towards
    adding one, which is the direction a house style with readings already leans.
    """
    return {str(r) for r in settings.language().get("plain_runs") or [] if r}


def reading_terms() -> tuple[str, ...]:
    """Short domain terms the owner reads out and stumbles on.

    From `language.reading_terms` in config.json. The run check only catches
    three ideographs or more, so a bald two-character term slips straight
    through and reaches a spoken line with no reading, which is the exact bug
    this is meant to stop. Nothing everyday belongs in the list, so it never
    fires on common words, and a properly wrapped `{word|reading}` is stripped
    before the scan, so only a genuinely bald term is flagged.
    """
    return tuple(str(t) for t in settings.language().get("reading_terms") or [] if t)


def furigana_present() -> list[str]:
    """Every compound in a line the owner reads out has its reading over it.

    Only when the profile asks for readings (`language.readings` in
    config.json). The speaking view renders `{word|reading}` as ruby and leaves
    bald text bald on purpose (`render.furi`), so a script line written without
    the markup reaches the owner with no reading, which is exactly the word they
    stumble on out loud. The prep step drops it most reliably on the quiet
    one-line status blocks, where the model copies bald examples from the prompt.

    This flags a run of three or more un-annotated ideographs, which in a
    working vocabulary is almost always a compound that wants a reading, while
    leaving everyday two-character words alone; `plain_runs()` and
    `reading_terms()` tune both halves. It reads only the spoken fields, the
    ones that become "what I say": the script lines, the pushback answers and
    any open question for the client. Drafts are messages, not speech, and are
    left to the eye.
    """
    if not settings.readings():
        return []
    data = board()
    bad: list[str] = []
    seen: set[tuple[str, str]] = set()
    plain, terms = plain_runs(), reading_terms()

    def scan(ref: str, where: str, text: str) -> None:
        bald = RUBY.sub("", text or "")
        for run in KANJI_RUN.findall(bald):
            if len(run) >= 3 and run not in plain and (ref, run) not in seen:
                seen.add((ref, run))
                bad.append(f"{ref} ({where}): 「{run}」 has no reading")
        for term in terms:
            if term in bald and (ref, term) not in seen:
                seen.add((ref, term))
                bad.append(f"{ref} ({where}): 「{term}」 has no reading")

    for t in data.get("tickets", []):
        ref = str(t.get("ref") or t.get("id") or "?")
        prep = t.get("prep") or {}
        for block in (prep.get("script") or []):
            head = block.get("heading", "status")
            for line in block.get("lines", []):
                scan(ref, f"script {head}", line.get("ja_ruby", ""))
        for q in (prep.get("open_questions") or []):
            scan(ref, "question", q.get("ja_ruby", ""))
        for p in (prep.get("pushback") or []):
            scan(ref, "pushback", p.get("say_ja", ""))
        for qa in ((prep.get("explainer") or {}).get("if_asked") or []):
            if isinstance(qa, dict) and qa.get("say_ja"):
                scan(ref, "explainer if_asked", qa.get("say_ja", ""))
    # The programme-wide rollup (`xws`, a historical name) is read out to the
    # same room, so it is held to the same rule as the standup script.
    for r in (data.get("xws") or {}).get("raised", []):
        ref = str(r.get("ref") or "?")
        for line in r.get("say", []):
            scan(ref, "rollup", line.get("ja_ruby", ""))
    return bad


def board_shape() -> list[str]:
    data = board()
    if _BOARD.get("error"):
        return [_BOARD["error"]]
    return B.check(data)


def board_freshness() -> list[str]:
    data = board()
    if not data.get("tickets"):
        return []
    rep = audit.Report()
    for one in audit.CHECKS + plugins.audit_checks():
        one(data, rep)
    return [line.strip() for lines in rep.groups.values() for line in lines]


SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Anthropic API key", re.compile(r"\bsk" r"-ant-[A-Za-z0-9_-]{20,}")),
    ("Slack token", re.compile(r"\bxox" r"[baprs]-[0-9A-Za-z-]{16,}")),
    ("GitHub token", re.compile(
        r"\b(?:ghp|gho|ghu|ghs|ghr)" r"_[A-Za-z0-9]{30,}|\bgithub_pat" r"_[A-Za-z0-9_]{30,}"
    )),
    ("AWS access key ID", re.compile(r"\bAKIA" r"[0-9A-Z]{16}\b")),
    ("1Password service account token", re.compile(r"\bops_eyJ" r"[A-Za-z0-9_-]{30,}")),
    ("PEM private key", re.compile(
        r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?" r"PRIVATE KEY-----"
    )),
)


def distribution_files(root: Path) -> list[str]:
    """Inspect the staged inventory on installed Macs, including those without Git."""
    manifest = root / "core" / ".bundle-files"
    if (root / ".git").exists() or not manifest.is_file():
        out = subprocess.run(
            ["git", "ls-files", "-z"], cwd=root, capture_output=True, text=True, check=True
        ).stdout.rstrip("\0").split("\0")
        for name in ("LICENSE", "core/meeting_book.py", "core/delivery_view.py", "core/desk_watch.py", "core/native_store.py", "core/native_http.py", "core/native_runtime.py", "core/credential_store.py", "core/connectors.py", "core/connector_http.py",
                     "core/connector_auth.py", "tests/connector_auth_test.py",
                     "packaging/windows_msix.py", "tests/windows_msix.py",
                     "core/workspace_transfer.py", "tests/workspace_transfer.py", "packaging/desktop.spec",
                     "tests/connectors_test.py", "packaging/desktop.py", "packaging/build_desktop.py",
                     "tests/portable.py", "packaging/dandori.png", "packaging/dock.png",
                     "packaging/dock.icns", "packaging/dandori.ico", "packaging/prepare_icons.swift", "core/workspace_store.py", "core/workspace_app.py",
                     "packaging/mac_updates.py", "packaging/update_bridge.m", "tests/release_updates_test.py",
                     "core/release_updates.py", "CONNECTORS.md", "packaging/dandori.svg", "core/workspace_ai.py", "core/connector_scout.py", "core/static/workspace.html",
                     "core/static/ticket.js", "core/static/ticket.css", "core/static/workspace.js", "core/static/workspace.css", "core/static/workspace-themes.css", "tests/workspace_test.py",
                     "tests/performance_delta.py", "tests/workspace_ai_test.py", "tests/connector_scout_test.py",
                     "tests/ticket_ui.js", "tests/local_http.py", "tests/handoff.js", "tests/workspace_ui.js", "core/desk_client.py", "core/static/christmas.css",
                     "packaging/launch_dandori.sh", "packaging/stage_runtime.py"):
            if name not in out and (root / name).is_file():
                out.append(name)
        return out
    if manifest.is_symlink() or not manifest.resolve().is_relative_to(root.resolve()):
        raise ValueError("Invalid package inventory")
    files = manifest.read_text(encoding="utf-8").splitlines()
    if "core/check.py" not in files:
        raise ValueError("Incomplete package inventory")
    for name in files:
        rel = Path(name)
        path = root / rel
        if (not name or rel.is_absolute() or ".." in rel.parts or path.is_symlink()
                or not path.resolve().is_relative_to(root.resolve()) or not path.is_file()):
            raise ValueError(f"Invalid or missing package file: {name!r}")
    return files


def private_markers(cfg: dict) -> list[tuple[str, str]]:
    """Local identity and workspace values that must never ship in a release."""
    needles: list[tuple[str, str]] = []
    example_values = {
        "owner.name": {"Alex Example"},
        "owner.email": {"alex.example@kraken.tech"},
        "client.name": {"Example Energy"},
        "client.short": {"EE"},
        "client.domains": {"example-energy.co.jp"},
        "asana.project.name": {
            "The client-shared project your tickets live in"
        },
        "meeting.name": {"Client Standup", "Daily Standup"},
    }

    def add(label: str, val: object, min_len: int = 4) -> None:
        s = str(val or "").strip()
        if len(s) < min_len or s in example_values.get(label, set()):
            return
        needles.append((label, s))

    if cfg:
        owner = cfg.get("owner") or {}
        add("owner.name", owner.get("name"))
        add("owner.email", owner.get("email"))
        add("owner.asana_user_gid", owner.get("asana_user_gid"))
        add("owner.slack_user_id", owner.get("slack_user_id"))
        for alias in owner.get("aliases") or []:
            add("owner.aliases", alias)

        client = cfg.get("client") or {}
        add("client.name", client.get("name"))
        add("client.short", client.get("short"), min_len=1)
        add("client.support_url", client.get("support_url"))
        for dom in client.get("domains") or []:
            add("client.domains", dom)

        meeting = cfg.get("meeting") or {}
        add("meeting.name", meeting.get("name"))
        for also in meeting.get("also") or []:
            if isinstance(also, dict):
                add("meeting.also.name", also.get("name"))
                add("meeting.also.link", also.get("link"))

        asana = cfg.get("asana") or {}
        add("asana.workspace_gid", asana.get("workspace_gid"))
        for proj in (asana.get("projects") or []) + (asana.get("exclude_projects") or []):
            if isinstance(proj, dict):
                add("asana.project.gid", proj.get("gid"))
                add("asana.project.name", proj.get("name"))

        slack = cfg.get("slack") or {}
        for ch in slack.get("channel_hints") or []:
            add("slack.channel_hints", ch)
        ch_ids = slack.get("channel_ids")
        if isinstance(ch_ids, dict):
            for ch_id in ch_ids.values():
                add("slack.channel_ids", ch_id)
        elif isinstance(ch_ids, list):
            for ch_id in ch_ids:
                add("slack.channel_ids", ch_id)
        for fc in slack.get("form_channels") or []:
            if isinstance(fc, dict):
                add("slack.form_channels.channel", fc.get("channel"))
                add("slack.form_channels.name", fc.get("name"))

        prio = cfg.get("prioritization") or {}
        add("prioritization.who", prio.get("who"))
        add("prioritization.slack_user_id", prio.get("slack_user_id"))
        add("prioritization.channel", prio.get("channel"))
        add("prioritization.channel_id", prio.get("channel_id"))
        add("prioritization.example_thread", prio.get("example_thread"))
        for gid in prio.get("ce_projects") or []:
            add("prioritization.ce_projects", gid)
        add("prioritization.cdl_owner_field", prio.get("cdl_owner_field"))

        db = cfg.get("database") or {}
        add("database.mcp", db.get("mcp"))
        add("database.conn", db.get("conn"))

    return needles


def tracked_files_are_generic() -> list[str]:
    """Nothing in config.json that names a real person, client or workspace,
    and no raw credentials or private keys, has leaked into a git-tracked file.

    Every CDL runs the same git-tracked core with their own local config.json
    and me/profile.md. A quick edit tested locally can easily leave a real
    client name, Asana project GID, Slack channel or API token in a prompt or
    module before a pull request is opened. Checking git ls-files catches that
    before commit, including on fresh clones / CI without config.json.
    """
    needles = private_markers(settings.conf())
    try:
        out = distribution_files(ROOT)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        return [f"Cannot verify distribution files: {exc}"]

    # A short value such as client.short ("EE") counts only as a whole word.
    # Matched as a substring, two letters turn up by chance in every embedded
    # base64 image, and a check that always fails is one nobody reads.
    def pattern(val: str) -> re.Pattern[str]:
        if len(val) >= 4:
            return re.compile(re.escape(val))
        return re.compile(rf"(?<![A-Za-z0-9+/]){re.escape(val)}(?![A-Za-z0-9+/])")

    found = [(label, val, pattern(val)) for label, val in needles]
    bad: list[str] = []
    for rel in out:
        path = ROOT / rel
        if path.suffix.lower() in {".png", ".icns", ".ico", ".jpg", ".jpeg", ".gif", ".webp"}:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for sec_label, sec_pat in SECRET_PATTERNS:
            if sec_pat.search(text):
                bad.append(f"{rel} contains a {sec_label}")
        for label, val, pat in found:
            if pat.search(text):
                bad.append(f"{rel} contains {label} from config.json ({val!r})")
    return bad


def mcp_server_holds() -> list[str]:
    """The local MCP server answers initialize, tools/list, and prompts/list cleanly."""
    proc = subprocess.run(
        [sys.executable, str(CORE / "mcp_server.py")],
        input=(
            '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n'
            '{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n'
            '{"jsonrpc":"2.0","id":3,"method":"prompts/list"}\n'
        ),
        cwd=ROOT, capture_output=True, text=True, timeout=10,
    )
    if proc.returncode != 0:
        return [f"mcp_server.py exited {proc.returncode}: {proc.stderr.strip()[:200]}"]
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    if len(lines) != 3:
        return [f"mcp_server.py returned {len(lines)} lines instead of 3"]
    try:
        init_res = json.loads(lines[0])["result"]
        ext = ((init_res.get("capabilities") or {}).get("extensions") or {}).get("io.modelcontextprotocol/ui")
        if not ext:
            return ["mcp_server.py missing io.modelcontextprotocol/ui extension capability"]
        tools = {t["name"] for t in json.loads(lines[1])["result"]["tools"]}
        prompts = {p["name"] for p in json.loads(lines[2])["result"]["prompts"]}
    except (ValueError, KeyError, TypeError) as exc:
        return [f"mcp_server.py tools/list malformed: {exc}"]
    if "dandori" not in prompts:
        return ["mcp_server.py missing 'dandori' MCP prompt"]
    wanted = {
        "dandori_board",
        "dandori_context",
        "dandori_inspect_account",
        "dandori_tick",
        "dandori_apply_patch",
        "dandori_sync_asana_status",
    }
    missing = wanted - tools
    return [f"mcp_server.py missing tools: {sorted(missing)}"] if missing else []


SOURCE_CHECKS = (
    ("Whose DANDORI this is", setup_state),
    ("Python parses", python_parses),
    ("JavaScript parses", javascript_parses),
    ("Tracked files carry no personal config", tracked_files_are_generic),
    ("Every fetch handles a failure", promises_are_caught),
    ("Every font shorthand is one the browser keeps", font_shorthands_hold),
    ("Live updates preserve typing and AI handoffs respect the chosen destination", desk_guards_hold),
    ("The page server stays on this Mac", local_server_stays_local),
    ("Installer and setup checks hold", installer_setup_holds),
    ("The background scout loses nothing and never loops", scout_delta_holds),
    ("Board updates stay unique and posted drafts match the week", board_updates_hold),
    ("Security boundaries and safe I/O invariants hold", core_invariants_hold),
    ("Renderer XSS escaping and formatting invariants hold", render_security_holds),
    ("The local MCP bridge answers cleanly", mcp_server_holds),
)
BOARD_CHECKS = (
    ("The board is the shape the renderers expect", board_shape),
    ("Spoken lines carry their readings", furigana_present),
    ("The board is up to date", board_freshness),
)
CHECKS = SOURCE_CHECKS + BOARD_CHECKS + (
    ("Every page renders", pages_render),
    ("A theme moves the paper, never the ink", themes_keep_the_text),
    ("The week shows the work the owner could start", week_shows_the_work),
)

# The board being stale is a thing for a refresh to fix, not a broken repo, so it
# is reported and does not fail the run. A desk nobody has set up or swept yet
# is the same: a fresh clone is not a broken one.
ADVISORY = {"The board is up to date", "Whose DANDORI this is"}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--quiet", action="store_true", help="one line per section")
    args = ap.parse_args()

    result = Result()
    for name, fn in BOARD_CHECKS if getattr(sys, "frozen", False) else CHECKS:
        result.add(name, fn())
    for name, fn in plugins.board_checks():
        try:
            problems = fn(board())
        except TypeError:
            problems = fn()
        result.add(name, problems)

    failed = 0
    for name, problems in result.sections:
        mark = "ok  " if not problems else ("note" if name in ADVISORY else "FAIL")
        if problems and name not in ADVISORY:
            failed += len(problems)
        print(f"[{mark}] {name}" + (f", {len(problems)}" if problems else ""))
        if problems and not args.quiet:
            for line in problems[:12]:
                print(f"         {line}")
            if len(problems) > 12:
                print(f"         and {len(problems) - 12} more")

    print()
    if failed:
        print(f"{failed} things to fix before this is worth loading.")
        return 1
    stale = sum(len(p) for n, p in result.sections if n in ADVISORY and n != "Whose DANDORI this is")
    new = sum(len(p) for n, p in result.sections if n == "Whose DANDORI this is")
    if stale:
        print(f"Nothing broken. {stale} things are out of date, which a refresh fixes.")
    elif new:
        print(f"Nothing broken. {new} things are not set up yet, which is expected on a fresh clone.")
    else:
        print("Nothing broken, nothing out of date.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
