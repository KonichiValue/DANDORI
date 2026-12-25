# DANDORI (段取り)

<img src="packaging/icon-192.png" alt="The DANDORI daruma" width="84">

**2.0.0 · Daruma Preview** brings tasks, replies, reviews and meeting records
together in Today. Pick Delivery, Engineering or Custom and work locally
without a model account. Choose the sources and AI tools you actually use.

DANDORI’s original code and documentation are available under the [MIT License](LICENSE).
You can use, change and redistribute them with the license notice. Third-party
components retain their own terms. Private workspaces and provider data are excluded.

### Start here

- **Desktop preview** · Launch DANDORI Preview, select a role, then add your first task. A Mac with a registered DANDORI service reopens that desk. A fresh installation uses private application storage.
- **Existing delivery desk** · The standalone v2 preview opens Today with a searchable queue beside the selected job. Use Meeting scripts for talking points and Q&A, or Milestones for progress and linked tickets. Your delivery board stays authoritative. Mark done changes the job. Archive in Today only hides the mirrored item. An already running older desk keeps its original interface.
- **Connections** · Use a team OAuth profile and explicitly preview a read before enabling it. See [connector setup](CONNECTORS.md) for supported data shapes, scopes and manual configuration. Verify each account and feature on the target tenant.
- **Updates** · Open Settings → App updates. The standalone preview requires a manual replacement. See [desktop release and transfer](packaging/RELEASE.md) for signed Mac and Windows update channels.
- **AI** · Claude Code can answer questions on a selected record using an approved model credential. Other assistants receive a reviewable copy. To allow a supported MCP client read-only access, explicitly enable sharing and run `python3 core/mcp_server.py --workspace-only` or the desktop executable with `--mcp --workspace-only`.
- **Privacy** · Personal notes are excluded from the AI preview. Backups are private local files. Use the encrypted transfer command when moving to another machine. Exit the app from Settings to stop the local server.

### Native rewrite in progress

[The Tauri 2 desktop build](desktop/README.md) opens the editable Today
workspace. Rust runs the loopback server, validates connections and OAuth
callbacks, schedules sync, and stores the workspace. It also handles concurrent
board merges, individual job edits, ticket projections and AI review checks.
Rust also handles native credential storage and workspace transfer records.
The Python host still runs Full desk rendering, client hooks, some application
commands, agent orchestration and transfer encryption.
Existing managed desks retain a single service. See the
[release checks](packaging/RELEASE.md) before switching that service to Rust.

Settings → Theme includes all nine original themes. On an existing
delivery desk, Today follows its saved theme until you choose a different
one. Closing Settings without saving restores the previous choice.

### Working in Today

- **Start the day** with Briefing when a brief exists for today. Due today also includes overdue work, follow-ups and holds to revisit. A job behind an open prerequisite stays in Open.
- **Track a job** by entering its number or ticket name. Red means it is yours, blue means waiting, amber means on hold, green means sent or done and grey means dropped. The next follow-up and owner appear in the queue.
- **Prepare a meeting** from Meeting scripts. Choose a ticket to switch between Japanese, English and both. Furigana controls the readings. Copy takes the spoken lines only. Team huddles and programme rollups have separate views. Meeting notes links to the sources recorded on the board.
- **Review a draft** before pasting it into the intended destination. Mark as posted records a message you already posted. It can move the job to Waiting. Undo is available briefly.
- **Check freshness** by selecting the sync status in the header. Check for changes starts a delivery check. Use the gear for Settings → Connections to reconnect a provider. A saved view can be out of date during an interruption.
- **Use an assistant** from the selected job, draft or script. Copy brief creates a portable handoff. Opening a desktop assistant can give it access to local project context. Only use an approved destination.
- **Week** groups meetings, notes, follow-ups and milestones by workday. Open a job directly or check which notes still need review. Suggested days are labelled separately from deadlines.
- **Open Full desk** for the original views and advanced delivery controls.

### Delivery desk

The original delivery workflow keeps My Work and What I Say together. It
checks Asana, Slack, Calendar and meeting notes, drafts replies for review,
and keeps every job on one permanent number until it closes. The following
sections describe that workflow and its original Mac setup.

![DANDORI desk: morning brief, weekly strip, and numbered to-do list](.github/DANDORI.png)

### What you actually get

- **Focus and Find.** Focus brings the to-do list to the top. Today only keeps due work and chases on that list. Both choices reset when you reopen the page. Press `/` and type an item number or words from its title. Exact job numbers come first, including full-width digits.
- **Automatic checks.** Checks run every 15 minutes by default on weekdays from 08:00 to 20:00 in your configured timezone. The open page updates changed sections in place, leaving a card you are editing alone until you finish. Open the sync menu to see the last verified check, next check and latest changes.
- **Meeting notes.** Calendar runs hourly from 07:00 to 20:00 on weekdays. After a work meeting, it checks for notes after about two minutes, then every five minutes for the first half-hour and every 15 minutes for up to two hours. New notes bring the next incremental check forward. The Mac must be awake and Google connected.
- **Quiet alerts.** Settings → Updates controls count-only macOS alerts for ticket changes and new meeting notes. Routine checks are silent.
- **Drafts ready to paste, with instant `Ask / Revise`.** Client language for the client, English for Kraken. Need a draft shorter, sharper, or softer? Click **`+ Ask / Revise`** right on the card for an in-place edit with 1-click **`Undo`**.
- **Choose an AI app.** Open the focused job in Grok Build, Claude Code, Claude Desktop or Codex. Review and edit the text before sharing it with ChatGPT or another assistant.
- **Your standup script (`What I say`).** Written in your house style before the room, with a pre-standup briefing, running order, and meeting notes folded back into the board after the call ends.
- **Automatic Asana Status on your tickets.** When a ticket is assigned to you and the work moves forward, DANDORI updates its Asana Status dropdown so you don't forget.

![Ticket card with Kraken build progress, numbered path to closing, and inline Ask / Revise](.github/card.png)

![What I say view: pre-standup briefing, running order, and spoken script](.github/standup.png)

---

## 🚀 Install

Check three things first:
- [ ] Kraken Mac with **Zscaler** connected
- [ ] **1Password** app signed in
- [ ] Access to **[hub.ai.ktl.net](https://hub.ai.ktl.net)**

Grab a coffee (~15 minutes, mostly clicking "Approve" in browser tabs).

### Option A: Signed Mac app

1. Open [Releases](https://github.com/KonichiValue/DANDORI/releases). Under **Assets**, look for `DANDORI-<version>-notarized.zip`.
2. If no signed ZIP appears, ask the maintainer. Skip older disk images, installer packages and GitHub source archives.
3. Unzip it, drag **DANDORI.app** to **Applications**, then open it. Keep macOS security settings unchanged.
4. If macOS blocks the app, stop and share the warning and version with your IT team.

DANDORI needs Python 3.9 or newer. Setup uses `~/Projects/DANDORI`. Back up existing work before switching from a source checkout.

### Option B: One line in Terminal

```bash
curl -fsSL https://raw.githubusercontent.com/KonichiValue/DANDORI/main/bootstrap.sh | zsh
```

(Clones if fresh, updates `core/` in place while preserving `clients/` if already installed.) Or clone directly:

```bash
git clone https://github.com/KonichiValue/DANDORI.git ~/Projects/DANDORI && ~/Projects/DANDORI/install.sh
```

---

## ✅ Setup

One page, seven green ticks, zero guesswork.

![DANDORI setup wizard](.github/setup.png)

1. **Install Claude Code.** Click the button (downloads over TLS and runs the official installer).
2. **Connect Kraken's model gateway.** Turn on **Integrate with 1Password CLI** in `1Password -> Settings -> Developer`. Create a key at [litellm.kraken.tech](https://litellm.kraken.tech), save it in your `Employee` vault as `LiteLLM API Key` (field `credential`), and click **Connect gateway**.
3. **Connect Asana, Slack, Google & Notion.** Enable all four at [hub.ai.ktl.net](https://hub.ai.ktl.net) (**MCP gateway -> My servers**), then click **Connect them** and approve each browser tab.
4. **Answer the setup questions.** Type your client's name (short code, terminal command, and standup title auto-fill), paste your Asana project link (both modern `/1/.../project/<gid>` and legacy `/0/<gid>` URLs work), and click **Save my answers**.
5. **Teach it your house style.** Edit your playbook right on the page (and click **Auto-fill Asana & Slack IDs**).
6. **Install the app.** The Mac app or `install.sh` completes this step.
7. **Build your board.** Click **Run the first refresh** (5 to 10 minutes while it reads your open world).

Your client settings (`0600` local permissions), house style, scripts, and board live in `clients/<client>/`, which git ignores completely.

---

## Working with an AI app

Use the arrow beside a job, draft or speaking card to choose the destination. Each handoff uses a fresh snapshot and flags pending sync or research that predates a ticket change. Preparing it uses no model calls.

- **Grok Build (Cursor), Claude Desktop and Codex** open the workspace or chat with a short pointer to a private local file. Open the folder in the selected app if prompted. If opening fails or links are restricted, paste the copied pointer into a chat with local file access.
- **Claude Code** starts in Terminal. A recent session for the same job can resume, or fork if still open. Local handoff files and screenshots are eligible for removal after 48 hours on the next desktop handoff.
- **ChatGPT and Copy brief** show an editable preview. Review confidential text and links before copying. Attach any screenshots separately. Opening ChatGPT opens a blank site without submitting the brief.

Use only destinations approved for the data involved. A local assistant may send what it reads to its model provider. Clients supporting DANDORI’s MCP App can also open `dandori_board` and use `dandori_context` for one job.

---

## Manual setup in Terminal

Prefer Terminal over the browser wizard, or running headless? Every step works from the shell:

```bash
cd ~/Projects/DANDORI
./install.sh                    # wire CLI, launchd agents, and Cursor/Claude MCP
./core/scripts/setup-mcp.sh     # connect Asana, Slack, Google, Notion MCPs
./core/setup.py                 # interactive Q&A for config.json and profile.md
./core/setup.py --check         # verify config, profile, and credentials
DANDORI refresh                 # build your first board
DANDORI check                   # verify syntax, security checks, and board integrity
```

See [core/setup/QUESTIONS.md](core/setup/QUESTIONS.md) for every field in `config.json`, or [core/setup/INTERVIEW.md](core/setup/INTERVIEW.md) to let an AI chat interview you instead.

---

## 🔧 When it sulks

| You see | Do this |
|---|---|
| `Permission denied (publickey)` on `git clone` | Use the signed ZIP if available, or use the HTTPS `bootstrap.sh` command above. |
| A service needs approval | Open **Settings → Connections** and click **Reconnect** next to the service. Approve in your browser. The desk verifies access and checks for missed changes when automatic updates are enabled. |
| Changes pending | A source check or board update is incomplete. Check **Connections** for a missing approval. **Check now** retries the delta. Full reconciliation runs automatically on first sync, after three days without verified coverage, and weekly. |
| Database replica expired | Click the sync pill and press **Log in** next to Database replica. |
| 1Password / credential error | Unlock 1Password and try again. Still stuck? Check step 2 on `/setup` (**#litellm**). |
| `UNKNOWN_CERTIFICATE_VERIFICATION_ERROR` | Zscaler is doing yoga. Give it 60 seconds to reconnect. |
| Anything else | Run `DANDORI check` (or `./core/check.py`). Ask in **#claudecode-help** or **#team-ai-foundations-requests**. |

### Updating & Packaging

- **Update to latest:** `~/Projects/DANDORI/bootstrap.sh` (updates `core/` for both git checkouts and `.dmg`/`.pkg` installs, never touches `clients/`).
- **Local testing only:** `DANDORI package`. Maintainers can [sign and notarize a release](packaging/RELEASE.md).
- **Deep dive:** Read [GUIDE.md](GUIDE.md) for the architecture and [AGENTS.md](AGENTS.md) for the AI rulebook.

---

## 📜 The four laws

1. **Never sends external messages.** Slack, Asana, Notion, and email are strictly draft-only. (Only your own Asana ticket's `Status` dropdown moves automatically if you leave that on.)
2. **Your board is yours.** Tickets appear because Asana assigns them to you, not because someone shouted in Slack.
3. **Nothing internal reaches the client.** Story points, queue positions, internal KT links, and engineer names are blocked by automated checks. Ask me how I know.
4. **Zero personal data in git.** Everything about you and your client stays inside gitignored `clients/<client>/`, and `DANDORI check` fails if anything personal leaks into a tracked file.
