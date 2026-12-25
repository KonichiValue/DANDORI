#!/usr/bin/env python3
"""The two dialogs: how to work this thing, and what to set.

Split out of `render_desk.py`, which had grown past 2200 lines. These are 240
lines of almost entirely static markup that nothing else on the page depends
on, and having them inline meant scrolling through the whole manual to reach
the code that draws a ticket.

`THEMES` lives here because Settings is the only thing that reads it, and
`check.py` holds it against the stylesheet: a theme offered here and not styled
in `base.css`, or styled and never offered, is a failed check rather than a
dead entry in a menu.
"""

from __future__ import annotations

import ide
import settings
from render import esc


def help_dialog() -> str:
    """How to work the thing, one keystroke away from every view.

    Written to be read standing up, thirty seconds before a standup. Every
    section answers "what do I press" first; the reason it works that way comes
    after, in one line, or not at all. The long version of any of this is in
    README.md, which is where it belongs.
    """
    cmd = settings.command()
    short = esc(settings.client_short())
    ticks = [
        (cmd, "Where everything is. Free, instant."),
        (f"{cmd} 4", "Job 4 is finished, nothing comes back."),
        (f"{cmd} 2 -w Alex", "Sent. Now sitting with Alex, not you."),
        (f"{cmd} 2 --mine", "They replied. Yours again."),
        (f"{cmd} 5 --dropped", "It went away. Add <code>-n</code> and why."),
        (f"{cmd} 1 --undo", "Forget that state entirely."),
    ]
    said = "".join(
        f'<li><span class="said">{esc(a)}</span><span class="does">{b}</span></li>'
        for a, b in ticks
    )
    asks = [
        ("what do you mean by that term?", "Answers on the card and stays there."),
        ("rewrite this with the latest from the refinement thread",
         "Reads the thread, rewrites the draft, says what changed."),
        ("is that true about refinement?",
         "Checks it. Says so when it cannot find the source."),
        ("this is done, close it", f"Moves the job, same as <code>{esc(cmd)} 29</code>."),
        ("I have sent this, it is with Alex now", "Parks it with them."),
    ]
    script_only = (
        "Japanese only" if settings.language().get("client") == "ja" else "the script only"
    )
    ask_rows = "".join(
        f'<li><span class="said">{esc(a)}</span><span class="does">{b}</span></li>'
        for a, b in asks
    )
    return f"""
<dialog class="help" id="help">
  <div class="help-in">
    <button class="help-close" type="button">Close</button>
    <h2>How to use this</h2>
    <p class="lead">Two tabs off one file. <b>{short} my work</b> is what you do.
    <b>{short} what I say</b> is the words for the next meeting.</p>

    <h3>Sync, prep, and Ask</h3>
    <ul class="say-list">
      <li><span class="said">Live sync pill</span><span class="does">Shows when
      DANDORI last checked Asana and Slack. Click it to see recent background
      updates, run <b>Check now</b>, run a <b>Full refresh</b>,
      or reconnect your database or Calendar.</span></li>
      <li><span class="said">Update prep</span><span class="does">On <b>what I
      say</b>. Sweeps any recent changes, then writes your speaking script for
      the next room.</span></li>
      <li><span class="said">Ask or change</span><span class="does">On every job,
      ticket and draft. Asks a question or makes a change to that one
      thing.</span></li>
    </ul>
    <p>In the background on weekdays (and when you return after copying a
    draft), a fast Haiku scout checks Asana and Slack on your schedule and runs
    a delta refresh only when something moved. Inside the 90 minutes before a
    room, once today's script is built, any ticket that moves has its speaking
    script updated automatically too.</p>

    <h3>Ask or change</h3>
    <p>Type, press <kbd>enter</kbd>, get an answer on the card in a minute or
    two. Questions and instructions both go in the same box:</p>
    <ul class="say-list">{ask_rows}</ul>
    <p>You never say which job you mean. The card sends its own draft, threads
    and earlier answers along with the question.</p>
    <p><b>Two things it will not do:</b> send anything to anybody, and decide by
    itself that a job is finished. It tells you it looks done and leaves it.</p>
    <p>Ask several at once, they queue. <b>Cancel</b> stops one.
    <b>Ask about this answer</b> digs into an answer, carrying the exchange with
    it, so <span class="said">why?</span> is a whole question there. <b>&times;</b>
    forgets one for good.</p>
    <p>The box above the tickets is for the day rather than one job: what to
    start on, whether tomorrow is covered. It answers in job numbers.</p>
    <p><b>For a long conversation</b>, press <b>Ask</b> in the header or
    <kbd>a</kbd>. The side panel is the same record as the cards, drawn as a
    chat: everything open, newest at the bottom, and each question follows on
    from the last answer until you press <b>New topic</b>. Pick which job it is
    about at the top; the strip under it names the job, its ticket and where it
    stands, with a link to its card. <b>Open in side panel</b> on any card's box
    carries what you typed over. <b>&middot;&middot;&middot;</b> clears this
    conversation or every one, and <b>&times;</b> on a question forgets just
    that one.</p>
    <p>Every answer says which model wrote it and how long it took. Pick the
    model next to the box: Opus writes the best client-language text, Sonnet is
    a third of the wait, Haiku is for a quick lookup. The choice sticks.</p>

    <h3>Moving a job</h3>
    <p>After posting a draft, press <b>Posted it</b> under its words. It says
    what it will do before you press it: wait on whoever replies, close the
    job, or note that one more draft is still to send. The arrow beside it is
    for when that is wrong, someone else answering or nothing coming back.
    Copying a draft lights its button up so it is waiting when you come back.</p>
    <p>For anything else, press its status, the coloured label on the right of every job. It lists
    the moves open from where the job stands, with an Undo for six seconds.</p>
    <ul class="say-list">
      <li><span class="said">With you</span><span class="does">Sent, waiting
      on who (filled from the draft, so <kbd>x</kbd> then Enter), done,
      dropped. The wait gets a chase day two working days out, and the next
      refresh looks for your message and their answer.</span></li>
      <li><span class="said">Waiting on Alex</span><span class="does">They
      replied, done, now with someone else, dropped.</span></li>
      <li><span class="said">Not yet</span><span class="does">Start it now, or
      close it.</span></li>
      <li><span class="said">Done</span><span class="does">Open it again.</span></li>
    </ul>
    <p><b>Sending a message is not finishing.</b> That is why it is a status
    and not a checkbox: if a reply is coming, the job goes to the person, not
    to done.</p>
    <p><b>Who it waits on is a person, not a sentence.</b> The picker starts
    with whoever the draft is addressed to, then the people on that ticket, the
    ones you wait on most, and the teams. Type to search by name, surname,
    kanji or team. <kbd>Enter</kbd> picks, <b>+</b> or <kbd>Shift</kbd>+<kbd>Enter</kbd>
    adds another, <kbd>Backspace</kbd> takes the last one off, and
    <span class="said">Use &ldquo;&hellip;&rdquo;</span> takes someone the board has not
    met yet. Their initials show on the job from then on.</p>
    <details class="help-fold">
      <summary>Optional Terminal shortcuts (for power users &amp; AI chats)</summary>
      <ul class="say-list">{said}</ul>
      <p style="margin-top:8px">Ask from a terminal: <code>{esc(cmd)} ask 8 "..."</code>, or open a Claude chat with <code>{esc(cmd)} chat</code>.</p>
    </details>

    <h3>The week, and your meetings</h3>
    <p>The strip draws every meeting on your Google Calendar beside your jobs.
    Work meetings are drawn in full, rooms with {short} in them in red; the rest fold
    under <b>N other meetings</b>. <b>Join</b> opens the Meet, <b>Notes</b> the
    notes doc, the title the event itself. From ten minutes before a meeting
    the header offers <b>Join &hellip; in 5m</b>.</p>
    <p>The calendar is read hourly through the working day and again just
    after a work meeting ends, which is when Meet attaches Gemini's notes.
    <b>Calendar 12m ago</b> reads it now. When notes arrive that the board has
    not read, <b>2 meeting notes to fold in</b> appears: it runs a refresh, which
    reads them and puts what was said on the tickets it touches.</p>
    <p>For that to happen on its own, turn on <b>Take notes with Gemini</b> in
    the Meet. Nothing here ever writes to the calendar.</p>

    <h3>The numbers</h3>
    <p>A job keeps its number until it closes, which is why &ldquo;do 3&rdquo;
    needs nothing else said, and why the list runs 3, 5, 2, 7 with gaps. The
    numbers on <b>what I say</b> are different: those are {short}'s own running order.</p>

    <h3>Cards, and what is folded</h3>
    <p>Open is what needs you. Everything else is folded, and the fold says what
    is behind it, so <b>Timeline, 10 moves today</b> has already answered you.
    The page remembers what you opened, per card.</p>

    <h3>Revising a draft or continuing in another app</h3>
    <p>Use <b>Ask / Revise</b> on a draft or script to change it here.
    Use the arrow next to a job’s AI button to choose a workspace.
    <b>ChatGPT web</b> and <b>Copy brief</b> let you review and edit the text
    locally. Paste the brief into your chosen chat when you are ready.</p>

    <h3>If a connection expires</h3>
    <p>Open <b>Settings → Connections</b> and reconnect the affected service.
    Approve access in your browser. With automatic updates on, the desk checks
    for missed changes once the connection is verified.</p>

    <h3>Where this page lives</h3>
    <p>This laptop only. A small server on <code>127.0.0.1</code>, which nothing
    else can reach, and the URL carries a random key as well. The private repo
    holds the code and the prompts, never <code>state/</code> or
    <code>output/</code>, so your tickets and drafts have never left the
    machine.</p>

    <h3>Keys</h3>
    <p><kbd>1</kbd> your work, <kbd>2</kbd> what you say, <kbd>/</kbd> find
    anything, <kbd>s</kbd> {script_only}, <kbd>T</kbd> sync targets, <kbd>,</kbd> settings,
    <kbd>[</kbd> <kbd>]</kbd> the week before
    and after, <kbd>?</kbd> this.</p>
    <p>On the To do list: <kbd>j</kbd> <kbd>k</kbd> move down and up,
    <kbd>x</kbd> opens the status of the job you are on, <kbd>&uarr;</kbd>
    <kbd>&darr;</kbd> walk its moves, <kbd>enter</kbd> opens its card,
    <kbd>u</kbd> undoes the last move.</p>
  </div>
</dialog>"""


# Every theme is a wash behind the cards and nothing else: no theme touches a
# semantic colour, a text colour or a size, so red still means the owner's work and the
# type is exactly as legible on all of them.
THEMES = (
    ("plain", "Plain", "White cards on grey. What this page always looked like."),
    ("kraken", "Kraken", "Aubergine, cream and Kraken pink, with the logo in the bar."),
    ("ukiyoe", "Ukiyo-e", "Washi paper under Hokusai's Fuji from Shichirigahama."),
    ("ai", "Ai 藍", "Indigo, deepest at the top, like a dipped cloth."),
    ("sakura", "Sakura 桜", "Warm pink, with a cherry branch in blossom."),
    ("christmas", "Christmas", "Pine, cranberry and a gold snowflake on ivory."),
    ("koke", "Koke 苔", "Quiet moss green, for an afternoon on one ticket."),
    ("sumi", "Sumi 墨", "Near monochrome, for when colour is in the way."),
    ("yoru", "Yoru 夜", "Dark. For the evening, when a white page is too much."),
)


def settings_dialog() -> str:
    """Personalisation, on Slack's terms: the background, and nothing else.

    A theme here is deliberately powerless. It sets one wash behind the cards
    and cannot reach a semantic colour or a font size, because the page is read
    sixty minutes before the owner speaks to the client, and a theme that made a
    client term a shade harder to read would be a bug with a settings entry.
    """
    def choices(key: str, rows: tuple) -> str:
        buttons = []
        for value, label, description in rows:
            swatch = (f'<span class="thm-sw thm-{esc(value)}"></span>' if key == "theme" else "")
            buttons.append(
                f'<button type="button" class="thm{" wide" if not swatch else ""}" '
                f'data-{key}-set="{esc(value)}" aria-pressed="false">{swatch}'
                f'<span class="thm-t"><b>{esc(label)}</b>{esc(description)}</span></button>'
            )
        return f'<div class="thms choices-{key}">{"".join(buttons)}</div>'

    tabs = (("connections", "Connections"), ("updates", "Updates"),
            ("appearance", "Appearance"), ("workspace", "Workspace"))
    nav = "".join(
        f'<button type="button" id="tab-{value}" role="tab" aria-controls="panel-{value}" '
        f'aria-selected="{str(i == 0).lower()}" tabindex="{0 if i == 0 else -1}">{label}</button>'
        for i, (value, label) in enumerate(tabs)
    )
    owner = settings.owner_name()
    ver = esc(settings.version_label())
    if owner:
        ws = settings.workstream()
        who = (
            f"{esc(settings.desk_name())} {ver} for <b>{esc(owner)}</b>"
            + (f", on {esc(ws)}" if ws else "")
            + f" with {esc(settings.client_name())}."
        )
    else:
        who = f"Nobody has set this {esc(settings.desk_name())} {ver} up yet."
    who += (
        " Your settings live in"
        f" <code>{esc(settings.client_rel(settings.CONFIG))}</code>, and your house style in"
        f" <code>{esc(settings.client_rel(settings.PROFILE))}</code>."
        ' <a href="/setup">Open the setup page</a> to change any of them.'
    )
    asana_status_block = ""
    if settings.asana_status_field().get("gid"):
        asana_status_block = '<h3>Asana status</h3>' + choices("astatus", (
            ("on", "Automatic", "Keep status in step on tickets assigned to you."),
            ("off", "Ask first", "Show Set in Asana on each card."),
        ))
    # An older service may reload these templates before it supports Today.
    workspace = '<h3 id="connections">Connections</h3>'
    updates = ""
    if getattr(settings, "WORKSPACE_UI", False):
        workspace = """<h3 id="connections">Workspace</h3>
    <p>Choose your role, assistant and sources.</p>
    <p><a class="btn" href="/workspace#settings">Roles &amp; connections</a>
    <a class="btn" href="/workspace">Open Today</a></p>
    <h3>Delivery desk access</h3>"""
        updates = '<h3>App version</h3><p><a class="btn" href="/workspace#updates">Check for app updates</a></p>'
    return f"""
<dialog class="help set" id="settings" aria-labelledby="settings-title">
  <div class="help-in">
    <div class="set-header">
      <h2 id="settings-title">Settings</h2>
      <button class="help-close" type="button" aria-label="Close settings">
        <svg width="18" height="18" viewBox="0 0 18 18" aria-hidden="true"><path d="M4 4l10 10M4 14L14 4"
          fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>
      </button>
    </div>
    <div class="set-nav" role="tablist" aria-label="Settings categories">{nav}</div>
    <p id="pref-error" role="status" hidden>Settings haven’t saved yet. Retrying automatically.</p>
    <section id="panel-connections" role="tabpanel" aria-labelledby="tab-connections">
    {workspace}
    <p>Approve a connection in your browser. Automatic updates will catch up when you reconnect.</p>
    <div class="chk-upgrade" data-sync-upgrade hidden>
      <b>Desk update ready</b>
      <p data-upgrade-note>Restart DANDORI once to enable the latest sync and workspace controls.</p>
      <button type="button" class="btn" data-restart-desk>Restart DANDORI</button>
    </div>
    <div class="chk-bar">
      <span class="chk-summary" role="status">Checking connections…</span>
      <span class="chk-when"></span>
      <button type="button" class="btn chk-go" data-check>Test connections</button>
    </div>
    <div class="chk-progress" role="status">
      <span data-connect-message></span>
      <a data-connect-link hidden target="_blank" rel="noopener noreferrer">Open sign-in page</a>
    </div>
    <ul class="chk-rows" aria-labelledby="connections"></ul>
    <p class="chk-note"></p>
    </section>
    <section id="panel-updates" role="tabpanel" aria-labelledby="tab-updates" hidden>
    {updates}
    <h3>Board updates</h3>
    <p>Checks run on weekdays from 08:00 to 20:00 and when you return after posting.
    A full review runs weekly or after a long gap.</p>
    {choices("auto", (
        ("15", "Every 15 min", "Standard"),
        ("30", "Every 30 min", "Fewer checks"),
        ("off", "Manual", "Check on demand"),
    ))}
    <h3>Meeting notes</h3>
    <p>With automatic updates on, the desk looks for Google notes about two minutes
    after a work meeting ends, then every 5 to 15 minutes for up to two hours.
    New notes trigger an update.</p>
    <h3>Update notifications</h3>
    <p>Show a quiet Mac notification for new meeting notes and ticket changes.
    Only counts appear. The sync menu always shows the latest update.</p>
    {choices("alerts", (("on", "On", ""), ("off", "Off", "")))}
    {asana_status_block}
    </section>
    <section id="panel-appearance" role="tabpanel" aria-labelledby="tab-appearance" hidden>
    <h3>Theme</h3>
    <p>Choose a background. Status colours stay consistent across themes.</p>
    {choices("theme", THEMES)}
    <h3>Motion</h3>
    {choices("motion", (("on", "On", "Follows Reduce Motion on your Mac."), ("off", "Off", "No transitions or waves.")))}
    <h3>Opening view</h3>
    {choices("open", (
        ("auto", "By the clock", "Show the script until your session starts."),
        ("desk", "My work", "Start with your tickets."),
        ("standup", "What I say", "Start with your script."),
    ))}
    </section>
    <section id="panel-workspace" role="tabpanel" aria-labelledby="tab-workspace" hidden>
    <h3>Your desk</h3>
    <p>{who}</p>
    <h3>Default AI workspace</h3>
    <p>Choose where to open a job or draft. You can switch apps on each card.</p>
    {choices("ai", (
        ("cursor", ide.label(), "Start a new chat in the project folder."),
        ("codex", "Codex", "Start a local chat with this task ready to review."),
        ("chatgpt", "ChatGPT web", "Review the brief, then copy it and open ChatGPT."),
        ("copy-brief", "Copy brief", "Review and copy the text for another service."),
        ("claude-code", "Claude Code", "Open Terminal and resume recent work on this job."),
        ("claude-desktop", "Claude Desktop", "Open the Code tab with your prompt ready."),
    ))}
    <h3>Reading position</h3>
    <p>Your open sections, view and reading position are saved as you work.</p>
    <div class="chk-bar">
      <button type="button" class="btn" data-forget-ui>Forget what I opened</button>
      <span class="chk-when" data-forget-said></span>
    </div>
    </section>
  </div>
</dialog>""" + handoff_dialog()


def handoff_dialog() -> str:
    """Local review before the user decides whether and where to paste a brief."""
    return """
<dialog class="handoff" id="handoff-preview" aria-labelledby="handoff-title" aria-describedby="handoff-info">
  <h2 id="handoff-title" tabindex="-1" autofocus>Review brief</h2>
  <p id="handoff-info"></p>
  <textarea id="handoff-brief" aria-label="Brief to copy" spellcheck="false"
            autocomplete="off" autocorrect="off" autocapitalize="off"></textarea>
  <div class="handoff-feedback">
    <span id="handoff-status" role="status" aria-live="polite"></span>
    <a id="handoff-link" href="https://chatgpt.com/" rel="noopener noreferrer" target="_blank" hidden>Open ChatGPT ↗</a>
  </div>
  <div class="handoff-actions">
    <button type="button" class="btn" id="handoff-cancel">Cancel</button>
    <button type="button" class="btn" id="handoff-copy">Copy only</button>
    <button type="button" class="btn" id="handoff-open" hidden>Copy and open ChatGPT ↗</button>
  </div>
</dialog>"""
