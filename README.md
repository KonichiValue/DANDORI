<img src="packaging/icon-192.png" alt="DANDORI daruma" width="76" align="right">

# DANDORI (段取り)

**A desktop workspace for the work between meetings.** Open Today to see what needs your attention, who owes you a reply and what to say on the next call. You can start with a single local task. Connect a delivery board when you need ticket history, prepared replies, bilingual scripts and milestones.

**Stable download · 2.1.1 · Build 22**  ·  [Download for Mac](https://github.com/KonichiValue/DANDORI/releases/download/v2.1.1/DANDORI-2.1.1-notarized.zip)  ·  [Release details](https://github.com/KonichiValue/DANDORI/releases/tag/v2.1.1)  ·  [Connector guide](CONNECTORS.md)  ·  [Build from source](desktop/README.md)

![Today shows the pickup task, draft and checklist beside a queue of red, blue and amber jobs.](.github/guide/today.png)

Use **✦ Ask DANDORI** to ask about a ticket in place. Choose **Share with [app]…** to review context for another assistant. Both follow ticket updates while you work.

*The screenshots follow a fictional library book drive. Start with job #48, confirm the collection with the driver and take the update into the morning meeting.*

[Install](#install) · [First launch](#first-launch) · [Today](#today) · [Meeting scripts](#meeting-scripts) · [Week](#week) · [Milestones](#milestones) · [Connections](#connections) · [Sync history](#how-freshness-works) · [AI and privacy](#ai-and-privacy) · [Updates and backups](#updates-and-backups) · [Troubleshooting](#troubleshooting)

## Install

**This repository publishes the signed Mac app and the Sparkle update feed.**

### New Mac installation

1. On an **Apple silicon Mac running macOS 12 or later**, download `DANDORI-2.1.1-notarized.zip` from the release above. The XML file is the signed update feed. GitHub’s source archives are for developers.
2. Double-click the ZIP in Finder. Drag **DANDORI.app** into Applications, then launch it from there. Keep the installed copy in one place so that your Dock shortcut continues to work.
3. Confirm that you see **Make DANDORI yours** or your existing workspace. Open the gear and scroll to **App updates** to check the installed version.

The signed app includes its runtime. Local tasks work without a separate Python installation, a company account or an AI subscription. Your organisation may require extra setup for its data sources.

### Already running a delivery desk?

A registered Mac service continues to own the board. The native window opens Today and uses that service’s database and scheduler. Existing job bookmarks open the same job in Today.

- Save edits and make a backup before upgrading. Leave the registered checkout, client directory and service in place.
- Choose **Update and restart** to upgrade both the app and the service. For versions before 2.0.8, follow [Switch a managed Mac to the signed release](packaging/RELEASE.md#switch-a-managed-mac-to-the-signed-release) with the matching source and signed app.
- Confirm that a familiar job number, its history and the last sync time still appear. Keep the previous build as an inactive rollback copy. Keep only one scheduler for the workspace.

**Windows and development builds** have a separate [build and test guide](desktop/README.md). The download above is the signed Mac release.

## First launch

![The welcome screen offers Delivery, Engineering and Custom profiles, theme selection and an optional assistant.](.github/guide/setup.png)

1. Choose **Delivery** for commitments and replies, **Engineering** for issues and reviews, or **Custom** to start with tasks. A role sets preferences. Connecting an account and granting access are separate steps.
2. Choose a theme and, optionally, a name and **Default app for briefs**. **Copy only** turns off item AI. The separate delivery assistant remains available through **Ask DANDORI**. You can change these choices later.
3. Open **Sync and privacy** to set the check interval, Mac notifications, quiet hours and assistant access. Leave sharing off unless you intend to let an assistant read Today.
4. Select **Start using Today**, then **＋ New task**. Try “Confirm the pickup window”. Select it to add a private note and save it.

A fresh workspace starts with Today. **Meeting scripts**, **Week** and **Milestones** appear with a delivery board. If your team uses the Asana and Slack desk, go to **Settings → Set up the Asana and Slack delivery desk**. For individual sources, use [Connections](#connections).

In **Settings → Theme**, preview Light, Dark, Plain, Kraken, Ukiyo-e, Ai 藍, Sakura 桜, Christmas, Koke 苔, Sumi 墨 or Yoru 夜. System follows the OS. On an existing desk, **Follow delivery desk** keeps its saved appearance. Select **Save settings** to keep a change.

## Today

### Decide what to work on

Start with **Due today** to see overdue delivery jobs, replies to chase and holds to revisit. **Open** keeps the rest of the work visible, including jobs that depend on another step. If a morning brief is available, **Briefing** links its highlights back to the work.

The coloured text above each title gives the job number, ticket and status. The selected card has a matching edge. Each status also has a written label.

| Status | What it means | What to do next |
| --- | --- | --- |
| Red · To do | The next action is yours. | Open the checklist or review a draft. |
| Blue · Waiting | Someone else owes you a reply. | Check the owner and follow-up date. Choose **Back to me** when the work returns. |
| Amber · On hold | The work is paused. | Check the reason and revisit date before resuming. |
| Green · Done or Sent | The action is complete. | Find it in **Closed** and use **Reopen** if needed. |
| Grey · Dropped | The action is no longer needed. | Check the history before reopening it. |

Use **Updates** to see unread changes. **Mark … shown as seen** applies to the visible results, up to 500 at once. It leaves hidden items and later replies unread. Search for a ticket title, a source or a job number such as `#48`. An exact number rises to the top.

### Working from a ticket · 2.0.8 source build

The first available step is marked **Up next**. A linked reply has a **Review Draft** button with its number and destination. Click it to open the matching message. If several replies could match, review their recipients or use **Ask DANDORI to prepare** on the step. This opens a question for review. It cannot send a reply or mark a step done.

**Save settings** stays at the top while you scroll. Theme changes preview immediately. Click Save to keep your preferences or Discard to cancel. If a database session is active but the bridge fails, choose **Delivery connections → Reconnect** on that bridge. The app retries the configured server separately from the browser login.

### Find a ticket or reply

In **Today**, search by a person’s name, an engineering key, the original Japanese title, or a few words from an update. You can also paste a Slack message link or an Asana task link. A different project path for the same Asana task still works. The match label shows why a ticket surfaced. Search checks the local board, including tickets outside the current queue. It cannot find a message the board has never collected.

Choose **My Work** and open a ticket to see **Next actions**. Each open job keeps its instructions, due date, checklist and saved replies together. If you start from a job, **Also on this ticket** shows the other open jobs. Past jobs stay collapsed. The **Drafts** filter is a shortcut across tickets. You can edit a reply on its ticket and record it there after sending. A hold keeps the reply available for review.

### Follow a ticket without losing your place

Select a job in the left column. Its ticket opens on the right with four tabs.

| Tab | What to look for |
| --- | --- |
| **Overview** | Current position, draft, checklist, dependencies and other jobs on the ticket. |
| **Script** | What to say, the meeting it belongs to and likely questions. |
| **Timeline** | Recent activity and links back to the evidence. |
| **Milestones** | The larger outcome, current phase and linked work. |

In the example, job #48 has three steps. Check off the box count, choose **View draft** and review the driver message. **Copy message** copies the original language. **Copy translation** copies the reading version. Open the destination link when available. Review the destination and send it yourself. **Mark as posted** records the message after you have sent it. Choose **Waiting on…** to name the person you need to hear from.

**Mark done** closes the job on the delivery board. **Private notes → Archive** hides the item in Today and leaves the delivery job open. If a newer edit arrives while you’re writing, keep your draft, choose **See latest** and compare before saving. Use **Undo** when offered.

Choose **Today → My Work** for one card per active ticket on the connected board. Due actions come first, followed by recently changed tickets. **Tracking** keeps tickets with no open action in view. A completed ticket stays visible while you have unfinished work on it. Open a card for the full checklist, timeline, milestones or **Share with [app]…**.

### Edit and review without leaving Today

- **Updates** shows unread items. Select one to see the recorded changes and open its timeline. If there is no comparison, the card shows the current summary or latest activity.
- **Request a draft…** opens an editable instruction on an active to-do without a saved draft. Review it and choose **Ask DANDORI**. The preview can read evidence and suggest a reply. It cannot change the job or send the message. A held draft stays available for review until the hold clears.
- **Edit or share draft → Edit draft** saves the original languages locally. Keep readings such as `{本|ほん}` when changing Japanese text. **Undo edit** restores the prior wording while the item is unchanged. A conflicting edit leaves your text available to copy.
- **Ask DANDORI** opens the delivery assistant for a job, ticket walkthrough, meeting script or draft. Pick a starter question or type your own. Add a screenshot if needed. Press ⌘ Enter on Mac or Ctrl Enter on Windows to submit. Ticket questions start in answer-only mode. Check **Allow board edits** to request a change. **Ask DANDORI to revise** starts with edits enabled for that draft. A saved conversation stays attached to its subject. Use **Clear conversation** to forget it.
- **Change Asana status to…** previews an eligible change on an assigned ticket. Confirm the exact change to update Asana or cancel to leave it alone. **Posted and close** records a message you already sent.
- **Settings → Connections → View sync coverage** lists the sources and scan schedule. **Edit delivery setup** opens the configuration form.

## Meeting scripts

The ticket reader separates the current status, words to say and questions to ask. Expand **If asked** for follow-up answers. Copying a script includes only the prepared lines.

**My week · Huddle prep** groups open actions, waiting items and work completed since Monday. When a team huddle is scheduled, look inside that meeting for this summary. Historical meeting copies exclude the live work list.

### Pick a meeting

![The Library check-in is selected. Four numbered tickets share one reading pane, with the first update highlighted.](.github/guide/meeting.png)

Open **Meeting scripts → Upcoming**. Each prepared meeting has a card with its date, start time and the number of updates. Choose **Library check-in** at 10:30 to see the four tickets for that call. The 14:00 volunteer orientation has its own card. Search by meeting name, ticket reference or title.

- **Upcoming** includes meetings in progress. The list starts with the earliest meeting. The main script follows the prepared speaking order. Team huddles show internal blockers and requests, while programme rollups use the cross-team talking points.
- **All tickets** includes tickets without a script. Open a ticket to check its timeline, actions and milestones. **Meeting notes** links to the saved sources when available.
- **Archive** shows past meetings, newest first. A meeting moves here at its scheduled end. If there is no length, the desk uses the configured standup length or 30 minutes. Date-only entries move at the end of the day. The local workspace retains prepared copies for up to 180 days after the meeting. Older meetings may have source notes only.

Drag a tab or focus it and press **Option + ←** or **Option + →** on Mac. This works for the main views, Today filters, meeting filters and ticket tabs. DANDORI saves the order on this device. The speaking order stays the same.

### During the call

Choose **Focus** to see one ticket at a time in larger type. The bar shows your position in the speaking order. Use **Next →** or the arrow keys while a navigation button has focus. Turn **Focus** off to see the full agenda and jump to a numbered ticket.

Choose **日本語**, **English** or **Both** when translations are available. **Furigana** toggles the readings above kanji. **Copy script** copies just that ticket’s spoken lines. In the example, the first sentence confirms that the library can take all 120 books. The next explains who will confirm the pickup time. **Questions & answers** stays folded until someone asks.

![All tickets includes the Books script, the changed Posters ticket and two tickets that still need scripts.](.github/guide/agenda.png)

- **Review changes** means activity has moved on since the script was prepared. Open **Ticket ↗ → Timeline**. Use **Update scripts** when the delivery assistant is configured. The earlier wording is folded in the meeting and copying is disabled until you have a current script.
- **Confirm meeting** means the date and time do not identify a unique slot. Check the calendar before speaking. A cancelled slot is marked **Cancelled**. Neither allows one-click copying from the meeting.

## Week

![Week in the Ai theme shows Monday’s two meetings, calendar links and the two jobs to follow up.](.github/guide/week.png)

Pick a weekday to see meetings, notes, follow-ups and milestone targets together. **Previous week**, **This week** and **Next week** change the five-day view. Search by meeting name, date, ticket or job number.

Use **Join**, **Calendar** or **Open notes** when the event supplies a link. A ticket reference opens its context. A job number takes you back to the action in Today. **Suggested day** is a planning hint. **Calendar unverified** means the displayed schedule may be incomplete.

## Milestones

![Autumn reading week is on track with two of four phases complete. The current delivery phase links to jobs 48 and 47.](.github/guide/milestones.png)

Select a milestone to check the owner, target date, intended outcome and current phase. The example shows two of four phases complete. The third phase depends on pickup and route confirmation. Select **#48** or **#47** to work on the specific blocker, or open a linked ticket for its history.

A phase count measures progress toward the milestone. A checklist count measures progress within one job. Completing a step on #48 can leave the delivery phase open while #47 still needs a reply.

## Connections

There are two ways for records to reach Today. **Add a source** connects a specific read tool to your workspace. **Delivery connections** checks access for a configured delivery desk. If the desk already brings in the work you need, start by checking its connections.

### Add a read-only source

1. Open **Settings → Connections → Add a source**. If your team has already provisioned an account, choose it. Otherwise, use **Open connections folder**, add the approved OAuth profile and select **Find new servers**. Managed devices may hide the folder action.
2. Choose **Sign in** and finish consent in your browser. Check the provider, account and requested permissions. Use a separate account ID for a second tenant.
3. Choose a team connection or **Find read tools**. Pick the service, read tool and feature. For a manual mapping, check the tool arguments and result fields against the [connector examples](CONNECTORS.md).
4. Select **Preview records**. Confirm the scope and sample before choosing **Connect this source**. Repeat for each feature you want to read.

A Calendar connection and a meeting-notes connection can have different permissions. A successful calendar preview alone cannot establish access to the transcript. Which providers and tools appear depends on your team’s configuration.

### Repair a delivery connection

![Delivery connections in Settings shows four ready services and a Reconnect action for Google. The signed Mac update controls are below.](.github/guide/connections.png)

1. Open **Settings → Connections → Delivery connections** and choose **Test connections**. Check the individual rows as well as the ready count.
2. Use **Reconnect** on the affected row, or **Log in** for a database replica. Complete the request with the intended account. If a browser tab does not appear, use **Continue sign-in** when offered.
3. Return to DANDORI. The sign-in controls stay disabled while approval is pending. Wait for the check to finish and verify that the row has a check mark. In the example, only Google needs attention.
4. Open the sync status in the header and choose **Check for changes**. Confirm the new check time. If a service still reports missing access, check the account and permissions before starting another request.

### How freshness works

![Sync status shows the last scan and full review, two linked tasks and the change in the pickup arrangements.](.github/guide/sync.svg)

In this example, the driver has confirmed the pickup window. Open **What changed?** to read the update, then select **Books · Timeline** to check the source. A ticket can change even when the job is still waiting. Use **Check for changes** to look for new activity before the next call.

**Settings → Sync and privacy** lets you check connected sources every 2, 5, 15 or 30 minutes, or manually. The delivery desk also has its own schedule. Its default is a check every 15 minutes on weekdays from 08:00 to 20:00 in the configured time zone. The device needs to be awake and the service running.

Routine checks look for changes since the last verified read. A source can require a fresh read if its checkpoint expires. A failed check leaves the saved view available and marks the gap. Open the header status to see coverage, new updates and meeting notes. New notes can bring the next check forward.

**What changed?** Open the sync status in the header. Today shows the first change on each affected ticket for the day. The history keeps the latest change for up to 40 tickets, including those with no open jobs. Choose **Timeline** to check the evidence. System notifications show counts only.

- **Check for changes** checks assigned work and follows upstream blockers and downstream dependents, even across teams. It stops at completed tasks and respects excluded projects. Missing reads and the 150-task safety limit leave a visible gap.
- **Slack follow-ups** include recent top-level messages in DMs linked to active work in the last seven days. References to work and nearby replies are candidates for review. Open sync status and choose **Review Slack** to see possible matches grouped by ticket. Each group lists the newest messages first. Open a message in Slack to confirm who replied. These suggestions stay separate from **What changed?** and do not block a restart after a successful sync. A merge offer alone leaves deployment unconfirmed.
- **Full review** checks the wider board for missed changes and stale preparation. Automatic full reviews run on initial setup, after long coverage gaps or for weekly maintenance. The header distinguishes scan time, board review, last completed full review and a later attempt without confirmation.

A call can finish before its transcript arrives. If the notes are still pending, check **Week** for the event and the time of the last calendar read. Give the source time to publish the notes before preparing another script.

## AI and privacy

![A job brief ready to edit, with Codex selected as the destination.](.github/guide/handoff.png)

- **Choose a model.** Auto uses the default from Claude Code. The picker reads local model aliases, the workspace model and any additional IDs in Claude Code’s `availableModels` when a conversation opens. Changes to these settings work without an app update. Your provider controls which models are available. Scheduled refreshes keep their own settings.
- **Ask about an item.** Choose an assistant in Settings. On a supported record, enter a question and choose **Review evidence**. Check the text and source before copying or asking Claude Code. Private notes stay out of the item preview.
- **Share with [app]…** Open a delivery job in Today or a ticket under Meeting scripts. The button is available even with **Copy only** selected. With that setting, the dialog starts on **Copy only**. For a reply, choose **Edit or share draft → AI brief for draft…**.
- **Choose the context.** Use **Selected job** for one task, **Ticket and open jobs** for related open work, **Meeting script** for speaking lines or **Selected draft** for a specific reply. Only relevant choices are enabled. Review the text and remove anything unnecessary. Choose **Draft my next reply** to check who owes an answer or **Prepare a spoken update** for two sentences you can say in a meeting. The brief flags possible Slack replies for the selected ticket without including the private messages or their links. Untouched ticket and job previews follow board changes automatically. Choose **Load latest** after editing to keep your earlier text for comparison. Reopen a numbered draft after a board change to confirm the right message.
- **Choose the destination.** Select **Grok Build / Cursor**, **Claude Desktop**, **Claude Code · Terminal** or **Codex**, then use **Open in…**. DANDORI saves the reviewed text in a private local file and gives the app instructions to read it. If opening fails, copy the brief or the file instructions. For **ChatGPT**, copy the text, open ChatGPT and paste it into a new chat. Your choice here leaves the default assistant unchanged.
- **Confirm delivery.** Check the prompt in the receiving app before sending. Grok Build may ask you to choose **Create Chat** and then **Send**. Codex may leave the prompt in a new draft. If Claude Desktop asks to trust the project and you only want to share the reviewed text, cancel, choose **Copy brief** and paste it into a new chat. Opening an app alone does not confirm it read the brief.
- **Check access.** A desktop assistant may have access to other project files and may send data to its provider. Use an approved assistant. The local preview excludes private Today notes.
- **Share Today through MCP only when needed.** Enable the option under **Sync and privacy** with an assistant selected. A supported client can use `python3 core/mcp_server.py --workspace-only` from the matching checkout. The read-only view includes source summaries and excludes private notes. Turn sharing off when finished.

Drafts stay drafts until you post them in the intended service. **Mark as posted** records your action locally. A configured delivery workflow can separately update the Status field on assigned Asana tickets. Check your team’s settings before enabling that automation.

Keep client folders, connector credentials, screenshots of live work, exports and backups out of Git. Report issues with fictional records or redacted examples. Never put access tokens or client secrets in a connection profile, issue or tool argument.

## Appearance

Choose **Match system**, **Light** or **Dark** at the top of Settings. Colors, artwork and seasonal themes follow, including **Year of the Sheep · 2027**. Completion effects follow your system’s reduced motion preference.

## Updates and backups

| Situation | How to handle it |
| --- | --- |
| Signed standalone Mac app | In **Settings → App updates**, enable **Check automatically** or choose **Check for updates**. Review the release and save any open drafts before restarting. |
| Registered Mac service | From 2.1.0, choose **Update and restart** in the header when a release is offered. On 2.0.8 and 2.0.9, use **Settings → App updates → Update and restart**. This verifies the signed download and matching background service, waits for edits and sync, and restarts the registered service. Older builds, changes to local service code and layout migrations require the [managed upgrade procedure](packaging/RELEASE.md#switch-a-managed-mac-to-the-signed-release). |
| Development or preview build | Check the mode shown in Settings. A build without a signed feed requires manual replacement. |
| Local recovery | Choose **Settings → Back up locally**. Keep the backup private. A recovery copy and a portable export serve different purposes. |

**Moving to another computer?** Read [Moving work to a new computer](packaging/RELEASE.md#moving-work-to-a-new-computer) first. Quit DANDORI on both machines, export to a new encrypted file and store its key separately. Restore before first launch on an empty target. Keep the old installation paused while you verify the board, job numbers and notes. Reconnect accounts and explicitly re-enable sync, AI and sharing.

The export includes the current delivery board, local tasks, notes and presentation preferences. Provider grants, external caches, client configuration, executable plugins and historical backups stay on the original machine.

## Keyboard shortcuts

| Action | Mac | Windows desktop |
| --- | --- | --- |
| Today | ⌘1 | Ctrl+1 |
| Meeting scripts | ⌘2 | Ctrl+2 |
| Milestones | ⌘3 | Ctrl+3 |
| Week | ⌘4 | Ctrl+4 |
| Find work | ⌘K or `/` | Ctrl+K or `/` |
| Sync status | ⌘⇧U | Ctrl+Shift+U |
| Settings | ⌘, | Ctrl+, |
| New task | `N` | `N` |
| Move through results | ↑ / ↓ | ↑ / ↓ |
| Back to list | Esc | Esc |

Close open dialogs first. Single-key shortcuts work outside text fields. Delivery shortcuts require the corresponding view.

## Troubleshooting

| What you see | What to check |
| --- | --- |
| The download seems to disappear | Check Downloads for an extracted **DANDORI.app**. Move it to Applications and open that copy. Use the signed ZIP linked above if you downloaded source code. |
| macOS blocks the app | Stop and record the warning and version. Confirm that the ZIP came from the release page and ask your administrator to check it. Keep macOS security settings enabled. |
| A blank workspace instead of your usual tickets | Confirm which app and workspace you opened. Check that the existing service is available before setting up another desk. Avoid starting a second scheduler. |
| Only Today is visible | Local tasks work before delivery setup. Check **Settings → Connections** and confirm that the intended delivery board is configured. |
| An item is missing | Clear the search and source filter. Check **Open**, **Closed** and **Archived**. Search Today by job number or choose **My Work** to include tickets without an open checklist. |
| Several cards have the same colour | Read their status lines. If all are Waiting, all will be blue. Use **Open** to see mixed states when present. |
| A script is missing from Upcoming | Open **All tickets** and check the slot, cancellation flag and latest ticket activity. |
| A source says changes are pending | Check the last verified time, finish any browser approval and retry **Check for changes**. An expired grant may require reconnecting the source. |
| A save conflicts with another change | Preserve your text and reload the latest item before applying the edit. Check whether the earlier edit already landed. |
| Restart is paused | Save drafts, finish any sign-in and let active checks finish. On a managed Mac, coordinate the service upgrade. |

## For contributors

The native desktop uses Tauri 2. Rust handles the local HTTP service, Today storage, sync scheduling, connection checks, board projections and credential access. Python still handles offline report rendering, client hooks, some application commands, agent orchestration and transfer encryption.

Start with the [architecture guide](GUIDE.md) and [native build instructions](desktop/README.md). Use a clean checkout and a disposable workspace. With Node and the project’s Python dependencies installed, these checks exercise the UI, connector consent and managed installation logic.

```sh
node tests/workspace_ui.js
node tests/ticket_ui.js
python3 tests/connector_auth_test.py
python3 desktop/verify_install.py
```

See [delivery setup fields](core/setup/QUESTIONS.md) for team configuration, [the connector guide](CONNECTORS.md) for approved read tools and [release engineering](packaging/RELEASE.md#native-window-and-managed-service) for packaging, notarization, signed updates and rollback.

## License

DANDORI’s original code and documentation are available under the [MIT License](LICENSE). Keep the license notice when redistributing them. Third-party components retain their own terms. Private workspaces and provider data are excluded.
