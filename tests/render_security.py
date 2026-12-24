#!/usr/bin/env python3
"""Regression tests for Track 2: renderer & frontend XSS hardening, auth,
thread safety, Python 3.9 timestamp handling, and performance speedups.

Run directly:
    python3 tests/render_security.py
"""

from __future__ import annotations

import ast
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "core"))

import calendar_sync
import io_util
import render
import render_brief
import render_desk
import render_desk_md
import render_milestone
import render_path
import render_standup
import render_week
import settings


PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ok    {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}\n          {detail}")


def test_xss_and_url_escaping() -> None:
    # 1. render_milestone escapes PHASE fallback state
    payload = '<img src=x onerror=alert(1)>'
    row_html = render_milestone.phase_row({"state": payload, "what": "Phase 1"}, 1)
    check(
        "render_milestone escapes unknown phase state",
        payload not in row_html and "&lt;img src=x onerror=alert(1)&gt;" in row_html,
        row_html,
    )

    # 2. render_week escapes e["at"]
    at_payload = '10:00" onmouseover="alert(1)'
    ev = {
        "at": at_payload,
        "until": '11:00" onclick="x',
        "title": "Standup",
        "start": "2026-06-01T10:00:00Z",
        "end": "2026-06-01T11:00:00Z",
        "link": "https://calendar.google.com/event?eid=1",
        "work": True,
    }
    mrow = render_week.meet_row(ev, date(2026, 6, 1))
    check(
        "render_week escapes e['at'] and e['until'] in attributes and text",
        'onmouseover="alert(1)' not in mrow
        and "&quot; onmouseover=&quot;alert(1)" in mrow,
        mrow,
    )

    # 3. render_standup uses esc_url, removes esc_attr, and emits no inline onerror
    check("render_standup removes redundant esc_attr alias", not hasattr(render_standup, "esc_attr"))
    vis_ticket = {
        "prep": {
            "explainer": {
                "visuals": [
                    {"url": "https://example.com/chart.png", "label": "Chart"},
                    {"path": "docs/diagram.png", "label": "Diagram"},
                ]
            }
        },
        "items": [],
    }
    vis_html = render_standup._explainer_visuals_html(vis_ticket)
    check(
        "render_standup visuals have no inline onerror and keep data-fb",
        "onerror=" not in vis_html and 'data-fb="../docs/diagram.png"' in vis_html,
        vis_html,
    )
    with mock.patch.object(render_standup, "room_link", return_value="javascript:alert(1)"):
        huddle_html = render_standup.render_huddle(
            {
                "huddle": {"for_date": "2026-06-01", "copy_block": "hello"},
                "milestones": [],
                "tickets": [],
                "sessions": [],
            }
        )
    check(
        "render_standup.render_huddle sanitises link via esc_url",
        "javascript:alert(1)" not in huddle_html and 'href="#"' in huddle_html,
        huddle_html,
    )

    # 4. render_path.evidence_html and render_desk emit no inline onerror
    ev_html = render_path.evidence_html([{"path": "docs/shot.png", "label": "Shot"}])
    check(
        "render_path.evidence_html removes inline onerror and preserves data-fb",
        "onerror=" not in ev_html and 'data-fb="../docs/shot.png"' in ev_html,
        ev_html,
    )
    desk_html = render_desk.render({"tickets": [], "sessions": []})
    # Packaging inlines the styles. A theme file can pass the source-level
    # guard but still be missing from the actual page after installation.
    missing = [key for key, _, _ in render_desk.render_dialogs.THEMES
               if desk_html.count(f'data-theme-set="{key}"') != 1
               or (key != "plain" and f'body[data-theme="{key}"]' not in desk_html)]
    check("each selectable theme ships in the standalone page", not missing, str(missing))
    desk_markup = re.sub(r"<script\b[^>]*>.*?</script>", "", desk_html, flags=re.I | re.S)
    check(
        "render_desk header icon uses data-err-remove instead of inline onerror",
        not re.search(r"\bonerror\s*=", desk_markup, re.I)
        and 'data-err-remove="1"' in desk_markup,
        "found inline onerror= attribute in rendered desk HTML",
    )


def test_post_html_regex_safety() -> None:
    # 1. _inline_html must never mutate bold markers inside <a> or <code>
    raw_url = "Check https://example.com/**foo**/*bar*/ok and **outside** and `**code**`"
    out = render._inline_html(raw_url, ruby=False, keep_links=False)
    check(
        "_inline_html preserves ** and * inside bare URL and <code>",
        'href="https://example.com/**foo**/*bar*/ok"' in out
        and "<strong>outside</strong>" in out
        and "<code>**code**</code>" in out,
        out,
    )

    md_link = "See [link](https://example.com/**a**/*b*) and **bold**"
    out_md = render._inline_html(md_link, ruby=False, keep_links=True)
    check(
        "_inline_html preserves ** and * inside markdown link href",
        'href="https://example.com/**a**/*b*"' in out_md
        and "<strong>bold</strong>" in out_md,
        out_md,
    )

    # 2. render.answered must never mutate **...** or {kanji|reading} inside <a> or <code>
    ans = render.answered(
        "Visit https://example.com/**bold**/{検針|けんしん} and `**raw** {検針|けんしん}` then **yes** {検針|けんしん}"
    )
    check(
        "render.answered does not mutate ** or ruby inside <a> or <code>",
        'href="https://example.com/**bold**/{検針|けんしん}"' in ans
        and "<code>**raw** {検針|けんしん}</code>" in ans
        and "<b>yes</b>" in ans
        and "<ruby>検針<rt>けんしん</rt></ruby>" in ans,
        ans,
    )

    # 3. render_path.link_draft_refs must not mutate inside <a> or <code> and escapes job_id
    step_html = render.code("See https://example.com/draft%201 and `draft 1` then send draft 1")
    linked = render_path.link_draft_refs(step_html, '9" onclick="x', {1})
    check(
        "link_draft_refs ignores <code> and <a>, links plain text, escapes job_id",
        "<code>draft 1</code>" in linked
        and 'href="#job-9&quot; onclick=&quot;x-draft-1"' in linked
        and 'onclick="x' not in linked,
        linked,
    )
    nested_link = '<a href="https://example.com/x">draft 1</a> and draft 1'
    linked2 = render_path.link_draft_refs(nested_link, "7", {1})
    check(
        "link_draft_refs never nests <a> inside existing <a>",
        '<a href="https://example.com/x">draft 1</a> and <a class="ds-dref" href="#job-7-draft-1">Draft 1</a>'
        == linked2,
        linked2,
    )


def _legacy_gloss_text(text: str, glossary: dict[str, str], seen: set[str]) -> str:
    """Reference copy of the pre-refactor gloss_text for exact equivalence & benchmarking."""
    if not text or not render.CJK.search(text) or render.jp_heavy(text):
        return text
    protected = [(m.start(), m.end()) for m in render.GLOSS_PROTECT.finditer(text)]
    covers = [
        (m.start(), m.end(), len(term))
        for term in glossary
        for m in re.finditer(re.escape(term), text)
    ]
    found = []
    for term in sorted(glossary, key=len, reverse=True):
        if term in seen:
            continue
        size, at = len(term), 0
        while True:
            i = text.find(term, at)
            if i < 0:
                break
            end = i + size
            if any(pa <= i < pb or pa < end <= pb for pa, pb in protected):
                at = end
                continue
            if any(a <= i and end <= b and length > size for a, b, length in covers):
                at = end
                continue
            prev_ch = text[i - 1 : i] if i > 0 else ""
            tail = text[end : end + 1]
            if (
                (tail.isascii() and (tail.isalnum() or tail == "_"))
                or render.CJK_WORD.match(tail)
                or render.CJK_WORD.match(prev_ch)
            ):
                at = end
                continue
            gloss = glossary[term]
            clean_g = re.sub(r"\s*\([^()]*\)", "", str(gloss)).strip() or str(gloss).strip()
            after = text[end : end + max(44, len(clean_g) + 8)].lower()
            words = sorted([w for w in re.split(r"\W+", clean_g.lower()) if w], key=len)
            if words and words[-1] in after:
                seen.add(term)
                break
            found.append((i, end, clean_g))
            seen.add(term)
            break
    for i, end, clean_g in sorted(found, reverse=True):
        if i > 0 and text[i - 1] in "(（" and text[end : end + 1] in ")）":
            text = f"{text[:end]}: {clean_g}{text[end:]}"
        else:
            text = f"{text[:end]} ({clean_g}){text[end:]}"
    return text


def test_glossary_correctness_and_speedup() -> None:
    glossary = {
        "検針": "meter read",
        "検針日": "meter read date",
        "月次検針": "monthly meter read",
        "検針IF": "meter read interface",
        "請求": "billing (invoicing)",
        "託送": "wheeling",
        "供給地点": "supply point",
        "切替": "switching",
        "廃止": "termination",
        "契約": "contract",
        **{f"用語{i}": f"glossary term {i}" for i in range(40)},
    }
    cases = [
        "Confirm 検針日 and 検針 before release.",
        "Already explained 検針日 (meter read date) so skip second 検針日.",
        "Do not touch `検針日` or 「検針」 or https://example.com/検針日 but gloss 検針.",
        "Parenthetical (検針) and fullwidth （託送） work cleanly.",
        "Identifier 検針X stays unsplit; compound 月次検針 uses longest term.",
        "Nested 検針IF uses longest match without splitting 検針.",
        "Self-explained 請求 billing should not double-gloss.",
    ]
    spec = render._compile_glossary(glossary)
    all_match = True
    mismatch = ""
    for line in cases:
        s1: set[str] = set()
        s2: set[str] = set()
        got = render.gloss_text(line, glossary, s1, spec)
        want = _legacy_gloss_text(line, glossary, s2)
        if got != want or s1 != s2:
            all_match = False
            mismatch = f"line={line!r}\n  got={got!r} seen={s1}\n  want={want!r} seen={s2}"
            break
    check("single-regex glossary matches legacy output across edge cases", all_match, mismatch)

    # Benchmark: build a board with 30 tickets x 10 lines containing CJK terms
    board = {
        "glossary": glossary,
        "tickets": [
            {
                "ref": f"T-{i}",
                "title_en": f"Review 検針日 and 請求 for batch {i}",
                "summary": "Check 月次検針, 託送, 供給地点, 切替, 廃止, and 契約 before standup.",
                "items": [
                    {
                        "id": i * 10 + j,
                        "title": f"Follow up on 検針 and 請求 ({j})",
                        "where_it_stands": "Waiting on 供給地点 confirmation after 切替.",
                        "steps": [
                            "Verify `検針日` in logs and check 託送 status.",
                            "Confirm 契約 and 廃止 dates with ops.",
                        ],
                    }
                    for j in range(5)
                ],
            }
            for i in range(30)
        ],
    }

    board_new = copy.deepcopy(board)
    t0 = time.perf_counter()
    render.apply_glossary(board_new)
    new_ms = (time.perf_counter() - t0) * 1000.0

    board_old = copy.deepcopy(board)
    t1 = time.perf_counter()
    for t in board_old["tickets"]:
        seen_t: set[str] = set()
        t["title_en"] = _legacy_gloss_text(t["title_en"], glossary, seen_t)
        t["summary"] = _legacy_gloss_text(t["summary"], glossary, seen_t)
        for it in t["items"]:
            seen_i: set[str] = set()
            it["title"] = _legacy_gloss_text(it["title"], glossary, seen_i)
            it["where_it_stands"] = _legacy_gloss_text(it["where_it_stands"], glossary, seen_i)
            it["steps"] = [_legacy_gloss_text(s, glossary, seen_i) for s in it["steps"]]
    old_ms = (time.perf_counter() - t1) * 1000.0

    speedup = old_ms / max(new_ms, 0.001)
    check(
        f"single-regex apply_glossary is faster than per-term regex ({old_ms:.1f}ms -> {new_ms:.1f}ms, {speedup:.1f}x)",
        speedup >= 2.0 and "検針日 (meter read date)" in board_new["tickets"][0]["title_en"],
        f"old={old_ms:.2f}ms new={new_ms:.2f}ms",
    )


def test_prefs_and_asset_caching() -> None:
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        p1 = td_path / "prefs1.json"
        p2 = td_path / "prefs2.json"
        p1.write_text(json.dumps({"desk-theme": "dark"}), encoding="utf-8")
        p2.write_text(json.dumps({"desk-theme": "light"}), encoding="utf-8")

        orig_prefs = render.PREFS
        try:
            render.PREFS = p1
            with mock.patch.object(json, "loads", wraps=json.loads) as spy:
                for _ in range(50):
                    got = render.prefs()
                    got["mutated"] = True
                parse_count = spy.call_count
            check(
                "render.prefs() caches across 50 reads and returns a copy",
                parse_count == 1 and render.prefs() == {"desk-theme": "dark"},
                f"parse_count={parse_count}, val={render.prefs()}",
            )

            # Mutating file invalidates cache
            p1.write_text(json.dumps({"desk-theme": "sepia", "extra": 1}), encoding="utf-8")
            check(
                "render.prefs() reloads automatically when file changes",
                render.prefs() == {"desk-theme": "sepia", "extra": 1},
                repr(render.prefs()),
            )

            # Switching render.PREFS path switches cache cleanly
            render.PREFS = p2
            check(
                "render.prefs() respects render.PREFS path reassignment",
                render.prefs() == {"desk-theme": "light"},
                repr(render.prefs()),
            )

            # Non-dict JSON returns {}
            p2.write_text("[1, 2, 3]", encoding="utf-8")
            check("render.prefs() returns {} for non-dict JSON", render.prefs() == {})
        finally:
            render.PREFS = orig_prefs

        # Asset cache test
        orig_static = render.STATIC
        try:
            render.STATIC = td_path
            asset_file = td_path / "test.css"
            asset_file.write_text("body{color:red}", encoding="utf-8")
            read_calls = 0
            orig_read = Path.read_text

            def counting_read(self: Path, *a, **kw) -> str:
                nonlocal read_calls
                if self == asset_file:
                    read_calls += 1
                return orig_read(self, *a, **kw)

            with mock.patch.object(Path, "read_text", counting_read):
                vals = [render.asset("test.css") for _ in range(25)]
            check(
                "render.asset() caches by (mtime_ns, size) across repeated reads",
                read_calls == 1 and vals[0] == "body{color:red}",
                f"read_calls={read_calls}",
            )

            asset_file.write_text("body{color:blue;margin:0}", encoding="utf-8")
            check(
                "render.asset() reloads when static file changes",
                render.asset("test.css") == "body{color:blue;margin:0}",
                repr(render.asset("test.css")),
            )
        finally:
            render.STATIC = orig_static


def test_asked_thread_safety() -> None:
    with tempfile.TemporaryDirectory() as td:
        asks_path = Path(td) / "asks.json"
        asks_data = {
            "asks": [
                {
                    "id": "a1",
                    "ref": "item:1",
                    "question": "Status?",
                    "answer": "All **good**.",
                    "asked_at": "2026-06-01 10:00",
                    "state": "done",
                },
                {
                    "id": "a2",
                    "ref": "board",
                    "question": "Today?",
                    "answer": "Start with 1.",
                    "asked_at": "2026-06-01 10:05",
                    "state": "done",
                },
            ]
        }
        asks_path.write_text(json.dumps(asks_data), encoding="utf-8")
        render.load_asks(asks_path)
        render_desk_md.load_asks(asks_path)

        errors: list[str] = []
        stop = threading.Event()

        def writer() -> None:
            for _ in range(80):
                try:
                    render.load_asks(asks_path)
                    render_desk_md.load_asks(asks_path)
                except Exception as exc:
                    errors.append(f"writer: {exc!r}")
            stop.set()

        def reader() -> None:
            while not stop.is_set():
                try:
                    html_out = render.thread_html("item:1")
                    if "All <b>good</b>." not in html_out:
                        errors.append(f"observed empty/torn render.ASKED: {html_out!r}")
                    md_out = render_desk_md.render_asks("item:1")
                    if not any("All **good**." in line for line in md_out):
                        errors.append(f"observed empty/torn render_desk_md.ASKED: {md_out!r}")
                except Exception as exc:
                    errors.append(f"reader: {exc!r}")

        threads = [threading.Thread(target=writer)] + [
            threading.Thread(target=reader) for _ in range(4)
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10)

        check(
            "render.ASKED and render_desk_md.ASKED are thread-safe under concurrent reloads",
            not errors,
            "; ".join(errors[:3]),
        )


def test_python39_parse_iso_and_non_numeric_ids() -> None:
    # 1. render_week.over with Z timestamps
    check(
        "render_week.over handles past Z timestamp",
        render_week.over({"end": "2020-01-01T00:00:00Z"}) is True,
    )
    check(
        "render_week.over handles future Z timestamp",
        render_week.over({"end": "2099-01-01T00:00:00Z"}) is False,
    )
    check(
        "render_week.over handles missing/invalid end safely",
        render_week.over({"end": "not-a-date"}) is False and render_week.over({}) is False,
    )

    # 2. render_week.render with non-numeric item IDs
    today_iso = settings.now().date().isoformat()
    board = {
        "tickets": [
            {
                "ref": "T-1",
                "title_en": "Test",
                "items": [
                    {"id": "non-numeric", "title": "Alpha", "urgency": "today", "due_by": today_iso},
                    {"id": 7, "title": "Beta", "urgency": "today", "due_by": today_iso},
                    {"id": "12-a", "title": "Gamma", "urgency": "today", "due_by": today_iso},
                ],
            }
        ],
        "sessions": [],
    }
    try:
        wk_html = render_week.render(board, board["tickets"], {"T-1": "t-1"})
        ok_wk = "Alpha" in wk_html and "Beta" in wk_html and "Gamma" in wk_html
    except Exception as exc:
        ok_wk = False
        wk_html = repr(exc)
    check("render_week.render handles non-numeric item IDs without ValueError", ok_wk, wk_html[:200])

    # 3. render_brief.freshness & at_words with Z timestamps
    now_utc = datetime.now(timezone.utc)
    recent_z = (now_utc - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    label, state = render_brief.freshness(recent_z, settings.now().date().isoformat())
    check(
        "render_brief.freshness parses Z timestamp",
        state == "ok" and bool(re.match(r"^\d{2}:\d{2}$", label)),
        f"label={label!r}, state={state!r}",
    )
    at_label = render_brief.at_words(recent_z)
    check(
        "render_brief.at_words parses Z timestamp",
        bool(re.match(r"^(?:\w{3}\s+)?\d{2}:\d{2}$", at_label)),
        repr(at_label),
    )

    # 4. render_desk.checked_status with Z timestamp
    with mock.patch.object(render_desk.scout, "load_seen", return_value={}), \
            mock.patch.object(render_desk.scout, "DELTA", mock.Mock(exists=lambda: False)):
        lbl, tone = render_desk.checked_status({"checked_at": recent_z})
    check(
        "render_desk.checked_status parses Z timestamp",
        tone == "ok" and "Up to date" in lbl,
        f"lbl={lbl!r}, tone={tone!r}",
    )

    # 5. render_desk_md.render_meetings with Z end timestamp
    fake_cal = {
        "fetched_at": recent_z,
        "events": [
            {
                "id": "e1",
                "date": today_iso,
                "at": "09:00",
                "until": "09:30",
                "title": "Morning Sync",
                "start": "2020-01-01T09:00:00Z",
                "end": "2020-01-01T09:30:00Z",
                "work": True,
                "notes": [{"url": "https://docs.google.com/document/d/1"}],
            }
        ],
    }
    with mock.patch.object(calendar_sync, "load_raw", return_value=fake_cal), \
         mock.patch.object(calendar_sync, "minutes", return_value={"e1": {"state": "unread", "refs": []}}), \
         mock.patch.object(calendar_sync, "unread_notes", return_value=[]):
        lines = render_desk_md.render_meetings({"tickets": []})
    joined = "\n".join(lines)
    check(
        "render_desk_md.render_meetings parses Z end timestamp",
        "Notes not folded in yet." in joined,
        joined,
    )


def test_frontend_security_with_node() -> None:
    node = shutil.which("node")
    if not node:
        check("node available for frontend security checks (skipped)", True)
        return

    script = r"""
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const root = process.argv[1];
const deskSrc = fs.readFileSync(path.join(root, 'core/static/desk.js'), 'utf8');
const mcpHtml = fs.readFileSync(path.join(root, 'core/static/mcp_app.html'), 'utf8');

// 1. Verify desk.js renderQeAnswerHtml safeHref + no inline onerror
const mFn = deskSrc.match(/function renderQeAnswerHtml\([\s\S]*?\n  \}/);
if (!mFn) throw new Error('renderQeAnswerHtml not found');
const sandbox = {
  esc: (s) => String(s == null ? '' : s).replace(/[&<>"]/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])),
};
vm.runInNewContext(mFn[0] + '\nthis.fn = renderQeAnswerHtml;', sandbox);

const rendered = sandbox.fn({
  summary: 'Summary',
  files: [
    { href: 'javascript:alert(1)', fallback: '/doc/ok.png', label: 'Bad1' },
    { href: '//evil.com/x.png', fallback: 'https://good.com/x.png', label: 'Bad2' },
    { href: '/doc/good.png', fallback: 'javascript:alert(2)', label: 'Good1' },
    { href: 'https://example.com/a.png', fallback: '/doc/fb.png', label: 'Good2' },
    { href: '/doc/no-rel-fb.png', fallback: '../docs/no-rel-fb.png', label: 'Good3' },
  ],
});
if (/onerror=/i.test(rendered)) throw new Error('inline onerror found: ' + rendered);
if (/javascript:/i.test(rendered)) throw new Error('javascript: leaked: ' + rendered);
if (/\/\/evil\.com/i.test(rendered)) throw new Error('protocol-relative URL leaked: ' + rendered);
if (!rendered.includes('href="/doc/good.png"') || rendered.includes('data-fb="javascript:')) {
  throw new Error('Good1 mishandled: ' + rendered);
}
if (!rendered.includes('href="https://example.com/a.png"') || !rendered.includes('data-fb="/doc/fb.png"')) {
  throw new Error('Good2 mishandled: ' + rendered);
}
if (rendered.includes('../docs/no-rel-fb.png')) {
  throw new Error('safeHref allowed ../docs/ fallback in desk.js: ' + rendered);
}

// 2. Verify mcp_app.html hardening functionally in vm
const mScript = mcpHtml.match(/<script>([\s\S]*?)<\/script>/);
if (!mScript) throw new Error('mcp_app.html script not found');
const posted = [];
const setProps = [];
let msgHandler = null;
let clickHandler = null;
const elMap = {
  list: { innerHTML: '', querySelector: () => null },
  detail: { innerHTML: '', querySelector: () => null },
  'fullscreen-btn': { hidden: true },
};
const getEl = (id) => {
  if (!elMap[id]) elMap[id] = { textContent: '', innerHTML: '', hidden: false, querySelector: () => null };
  return elMap[id];
};
const parentWin = { postMessage: (msg) => posted.push(msg) };
const mcpSandbox = {
  window: {
    parent: parentWin,
    addEventListener: (ev, fn) => { if (ev === 'message') msgHandler = fn; },
  },
  document: {
    body: { dataset: {}, scrollHeight: 500 },
    documentElement: {
      scrollHeight: 500,
      style: { setProperty: (k, v) => setProps.push([k, v]) },
    },
    getElementById: getEl,
    querySelectorAll: () => [],
    addEventListener: (ev, fn) => { if (ev === 'click') clickHandler = fn; },
  },
  navigator: { clipboard: { writeText: () => Promise.resolve() } },
  setTimeout: () => 0,
  clearTimeout: () => {},
  Promise, Object, Array, String, Number, Math, parseInt, console,
};
vm.runInNewContext(mScript[1], mcpSandbox, { filename: 'core/static/mcp_app.html' });

// 2a. Non-parent message is ignored
msgHandler({
  source: {},
  data: {
    jsonrpc: '2.0',
    method: 'ui/notifications/host-context-changed',
    params: { styles: { variables: { '--ignored': 'red' } } },
  },
});
if (setProps.length !== 0) throw new Error('non-parent message was processed');

// 2b. Only CSS keys starting with -- are applied
msgHandler({
  source: parentWin,
  data: {
    jsonrpc: '2.0',
    method: 'ui/notifications/host-context-changed',
    params: { styles: { variables: { '--bg': '#fff', 'background': 'url(x)', 'color': 'red' } } },
  },
});
if (setProps.length !== 1 || setProps[0][0] !== '--bg') {
  throw new Error('CSS var filter failed: ' + JSON.stringify(setProps));
}

// 2c. d.num XSS payload is escaped in renderDetail
msgHandler({
  source: parentWin,
  data: {
    jsonrpc: '2.0',
    method: 'ui/notifications/tool-result',
    params: {
      structuredContent: {
        initial_ref: 'item:1',
        board: {
          owner: 'Me',
          tickets: [{
            ref: 'T-1',
            title_en: 'Test',
            items: [{
              id: 1,
              state: 'todo',
              title: 'Job 1',
              steps: [],
              steps_done_flags: [],
              drafts: [{
                num: '1"><img src=x onerror=alert(1)>',
                target: 'Slack',
                link: 'javascript:alert(1)',
                copy_plain: 'hi',
                sent: false,
              }],
            }],
          }],
        },
      },
    },
  },
});
if (elMap.detail.innerHTML.includes('<img src=x onerror=alert(1)>')) {
  throw new Error('d.num was not escaped: ' + elMap.detail.innerHTML);
}
if (elMap.detail.innerHTML.includes('javascript:alert(1)')) {
  throw new Error('javascript: draft link was rendered: ' + elMap.detail.innerHTML);
}

// 2d. ui/open-link blocks javascript: and // URLs, allows https://
const beforeCount = posted.length;
const makeTarget = (url) => ({
  id: '',
  closest: (sel) => (sel === '[data-url]' ? { dataset: { url } } : null),
});
clickHandler({ target: makeTarget('javascript:alert(1)') });
clickHandler({ target: makeTarget('//evil.com/x') });
clickHandler({ target: makeTarget('data:text/html,hi') });
if (posted.length !== beforeCount) {
  throw new Error('unsafe URL triggered ui/open-link: ' + JSON.stringify(posted.slice(beforeCount)));
}
clickHandler({ target: makeTarget('https://example.com/ok') });
const sent = posted.slice(beforeCount);
if (sent.length !== 1 || sent[0].method !== 'ui/open-link' || sent[0].params.url !== 'https://example.com/ok') {
  throw new Error('valid https URL did not trigger ui/open-link: ' + JSON.stringify(sent));
}
// A single click loads one context. Failed reads must never submit a stale prompt.
(async () => {
  const settle = () => new Promise(resolve => setImmediate(resolve));
  const press = selector => clickHandler({target:{closest:key=>key===selector ? {dataset:{refineDraft:"1"}} : null}});
  const answer = (req, result) => msgHandler({source:parentWin, data:{jsonrpc:"2.0",id:req.id,result}});
  let count = posted.length;
  press("[data-refine-draft]");
  press("[data-refine-draft]");
  const reads = posted.slice(count).filter(msg=>msg.method === "tools/call");
  count = posted.length-1;
  if (reads.length !== 1 || reads[0].params.name !== "dandori_app_context")
    throw Error("Duplicate context request");
  answer(reads[0], {isError:true,content:[{type:"text", text:"failed"}]});
  await settle();
  if (posted.length !== count+1 || !getEl("focus-bar").hidden) throw Error("Unverified context pinned");
  press("[data-do-job]");
  answer(posted[posted.length-1], {content:[{type:"text", text:"exact job"}]});
  await settle();
  const pin = posted[posted.length-1];
  if (pin.method !== "ui/update-model-context") throw Error("No verified context");
  answer(pin, {});
  await settle();
  const msg = posted[posted.length-1];
  if (msg.method !== "ui/message" || posted.length !== count+4) throw Error("Duplicate context transfer");
  answer(msg, {});
  await settle();
  press("[data-done-job]");
  answer(posted[posted.length-1], {isError:true});
  await settle();
  if (!getEl("act-toast").textContent.includes("failed")) throw Error("Failed tick reported success");
  console.log('NODE_OK');
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
    proc = subprocess.run(
        [node, "-e", script, str(ROOT)],
        capture_output=True,
        text=True,
        check=False,
    )
    check(
        "desk.js safeHref and mcp_app.html XSS/origin/CSS/URL checks pass in Node",
        proc.returncode == 0 and "NODE_OK" in proc.stdout,
        (proc.stderr or proc.stdout).strip(),
    )


def test_python39_ast_compatibility() -> None:
    targets = [
        ROOT / "core" / "render.py",
        ROOT / "core" / "render_desk.py",
        ROOT / "core" / "render_path.py",
        ROOT / "core" / "render_week.py",
        ROOT / "core" / "render_standup.py",
        ROOT / "core" / "render_milestone.py",
        ROOT / "core" / "render_brief.py",
        ROOT / "core" / "render_desk_md.py",
        ROOT / "tests" / "render_security.py",
    ]
    bad: list[str] = []
    for path in targets:
        try:
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=(3, 9))
        except SyntaxError as exc:
            bad.append(f"{path.name}: {exc}")
    check("all touched Python files parse cleanly with Python 3.9 AST", not bad, "; ".join(bad))


def main() -> int:
    now = settings.now().date()
    ms = {"id":"test","name":"Target", "status":"on-track", "target":(now - timedelta(days=1)).isoformat()}
    card = render_milestone.one(ms, {}, {})
    check("Past targets prompt review without overwriting the team status",
          "Review target" in card and "1 day late" in card and "On track" not in card and ms["status"] == "on-track")
    check("Closed milestones never age as overdue", "late" not in
          render_milestone.markdown({"milestones":[dict(ms, status="done")]}))
    warning = render_standup.prep_warning({"script":{"built_at":"2026-01-01T09:00"}},
        [{"ref":"A&B", "events":[{"on":"2026-01-03"}]}], {"A&B":"prep-a"})
    check("Speaking warning links to changed cards", 'href="#prep-a">A&amp;B' in warning)
    rows = render.tracked([{"items":[{"id":1,"state":"waiting","waits_on":{"chase_on":"2026-02-01"}},
                                     {"id":2,"state":"waiting","waits_on":{"chase_on":"2026-01-01"}}]}])
    check("Waiting jobs sort by next follow-up", rows[0][1]["id"] == 2)
    item = {"id": 7, "title": "Review", "prepared": {"built_at": "2026-01-02"}}
    ticket = {"events": [{"on": "2026-01-03"}, {"on": "2026-01-01"}]}
    check("A newer event flags old findings", "Newer activity on 2026-01-03" in
          render_path.item_html(item, ticket=ticket))
    item["prepared"]["built_at"] = "2026-01-03"
    check("Reviewed findings stay clear", "Newer activity" not in
          render_path.item_html(item, ticket=ticket))
    test_xss_and_url_escaping()
    test_post_html_regex_safety()
    test_glossary_correctness_and_speedup()
    test_prefs_and_asset_caching()
    test_asked_thread_safety()
    test_python39_parse_iso_and_non_numeric_ids()
    test_frontend_security_with_node()
    test_python39_ast_compatibility()
    print(f"\n{PASS} passed, {FAIL} failed.")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
