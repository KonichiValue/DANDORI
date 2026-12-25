# DANDORI connections

Today works with local tasks before sign-in. Each approved server can supply one
source per feature for an account. You can mix providers across features, or use
two accounts for the same feature. Choose a new account ID for each tenant and
user. The existing Asana and Slack delivery desk has a separate setup.

## Provision an account

Use an administrator-reviewed **HTTPS Streamable HTTP MCP server** with
read-only permissions. Verify the operator, tenant, endpoint, exact tools and
scopes. A tool's description or read-only annotation alone cannot establish trust.

Provision variables in the environment that **starts the DANDORI process**.
A Finder or Start menu launch does not inherit settings from an unrelated
terminal. Restart any running instance after changing the configuration.
The examples use the account ID `team`. IDs start with a lowercase letter and
contain up to 48 lowercase letters, digits or underscores. Use uppercase in
environment variable names.

### Browser sign-in

Register a public desktop client with an ephemeral loopback redirect such as
`http://127.0.0.1:49152/oauth/callback`. The path stays fixed and the port varies.
Enable the authorization code flow with PKCE S256. The provider must publish
matching protected-resource and OAuth or OpenID metadata on the approved
origins. Specify exact issuer, endpoint, authorization and token URLs. Set the
smallest read scope accepted by that server. Include `offline_access` only if
approved and supported. Never provision a client secret.

Save the following example as a local `team-oauth.json`, replacing the
illustrative values with approved metadata.

```json
{
  "endpoint": "https://tools.example.org/mcp",
  "issuer": "https://login.example.org/tenant",
  "authorization_endpoint": "https://login.example.org/tenant/authorize",
  "token_endpoint": "https://login.example.org/tenant/token",
  "client_id": "registered-dandori-desktop",
  "scope": "tasks.read offline_access"
}
```

For a source checkout on macOS, launch from the repository root.

```zsh
export DANDORI_MCP_TEAM_OAUTH="$(cat "$HOME/team-oauth.json")"
python3 packaging/desktop.py
```

For a source checkout on Windows with Python and timezone data installed,
use PowerShell from the repository root.

```powershell
$env:DANDORI_MCP_TEAM_OAUTH = Get-Content -Raw "$HOME/team-oauth.json"
python packaging/desktop.py
```

For a frozen desktop build, substitute the path to the packaged executable for
the Python command. For managed deployment, configure these variables in the
approved launcher. OAuth grants are scoped to the workspace, connection ID,
endpoint and policy. They are held in macOS Keychain or Windows Credential
Manager. A refresh token, when issued, enables renewal without another prompt.
A locked vault or denied consent requires user action.

### Pre-provisioned read token

As an alternative, inject both `DANDORI_MCP_TEAM_ENDPOINT` and
`DANDORI_MCP_TEAM_TOKEN` through the managed launcher using a scoped bearer
credential for that exact endpoint. Rotate it in the launcher and restart.
OAuth takes precedence when both are configured. Keep tokens out of shell
history, logs, templates, repositories, tool arguments and screenshots.
Never copy another app's credentials.

## Verify in Today

1. Open **Settings → Connections → Add a source**. Select the account.
2. For OAuth, choose **Sign in** and complete approval in the system browser.
   Return to DANDORI within three minutes.
3. Use **Find read tools**. Choose a service preset and a tool that reads only
   the intended project, conversation or calendar. Supply fixed arguments from
   its schema, for example `{"project":"12345"}` if the tool accepts that key.
4. Check the feature and result fields. Use **Test read**, review the sample
   and count, then choose **Connect this source**. Repeat for each feature.
5. Choose a check interval or manual updates. Re-test a mapping when its
   signed-in account, tool definition or permissions change.

The presets cover Asana, Jira, Slack, Teams, Outlook, Google Calendar, Google
Drive notes, Teams transcripts, GitHub and a generic knowledge search. They
describe common JSON layouts. Confirm the actual tool schema before enabling
a source. Chat access does not grant transcript access. A file listing supplies
metadata unless the mapped tool also returns the body.

For a custom source, choose `work`, `chat`, `calendar`, `meetings`, `reviews` or
`knowledge`. A result mapping for a paged issue list might look like this.

```json
{
  "items": "data",
  "fields": {
    "id": "gid",
    "title": "name",
    "updated_at": "modified_at",
    "url": "permalink_url"
  },
  "page_arg": "offset",
  "next_field": "next_page.offset"
}
```

Use an empty `items` string for a top-level array. Every record needs a stable
ID and a title or text. Field paths traverse objects with dots. Omit both
paging keys for an unpaged tool. For a true delta feed, add `cursor_arg` and
`cursor_field` together. A change cursor must be available on the final
page. Supply opaque tokens only. DANDORI never follows provider-supplied URLs
as page cursors. Use explicit boolean `deleted` fields for removals. An item
missing from search results is not proof of deletion.

## Optional direct delivery-desk checks

The existing CDL workflow uses its legacy Claude adapter by default.
For a reviewed, compatible deployment, set `DANDORI_SCOUT_MCP` to JSON in the
launch environment. Replace every placeholder with the **64-character
schema_hash** returned by tool discovery. The workspace must be the absolute
resolved client directory, using escaped backslashes on Windows. The following
example shows a subset of tools.

```json
{
  "workspace": "/absolute/path/to/clients/example",
  "servers": {
    "asana": {
      "id": "tasks",
      "endpoint": "https://tasks.example.org/mcp",
      "tools": {"search_tasks": "<hash>", "get_task": "<hash>"}
    },
    "slack": {
      "id": "chat",
      "endpoint": "https://chat.example.org/mcp",
      "tools": {
        "slack_read_thread": "<hash>",
        "slack_search_public_and_private": "<hash>"
      }
    }
  }
}
```

Provision each referenced account separately as above. In a trusted checkout,
the following read-only inspection lists names and fingerprints for an already
authorised account. Run from the `core` directory using the same workspace and
launch environment. Replace `tasks` with the account ID.

```python
import connectors, workspace_app
account = workspace_app.catalog()["tasks"]
cfg = {"id": account["id"], "endpoint": account["endpoint"]}
for tool in connectors.discover(cfg, resolve_token=workspace_app.resolve_token):
    print(tool["name"], tool["schema_hash"])
```

Review the schema and provider behaviour before pinning. Add
`slack_read_channel`, `slack_read_canvas`, Google `gmail_search_messages`
and Notion `notion-query-meeting-notes` if needed by the configured checks.
A `google` entry with only `calendar_search_events` enables direct calendar
reads independently. If absent, the calendar keeps its legacy path.

The delivery desk requires its existing response formats and exact tool names.
A missing pin, incomplete read or schema change stops direct verification and
preserves the previous checkpoint. Changed evidence can still trigger paid
analysis. Full reviews and legacy sign-ins still require Claude. Remove the
direct policy and restart to return to the legacy transport.

## Operational limits

- The remote client accepts eligible read tools with explicit `readOnlyHint`,
  reviewed schemas and JSON output. It does not install arbitrary local servers
  or support custom parameter headers, redirects or query-string endpoints.
- Reads have a 45-second budget, up to 20 pages and 5,000 mapped records.
  Narrow the scope on limit errors. A provider rate limit postpones retry.
- Workspaces sync while DANDORI runs and the device is awake. A stale provider
  or delayed transcript cannot be reported as a verified new result.
- Disconnecting removes local access for the unused account. Revoke the grant
  at the provider too when decommissioning. Remove any launcher credentials.
  Keep local backups and support diagnostics private.

## Set up without a shell

Open **Settings → Connections → Add a source → Open connections folder**.
Save the approved public OAuth metadata above as `team.json` in that folder,
then choose **Find new servers**. The filename supplies the account ID.
Use a different ID for a different tenant or account. Never place tokens or
client secrets in these files. Launcher configuration has priority.
Set `DANDORI_MANAGED=1` to disable local profile discovery and the folder action.

For one-click setup, an administrator can supply `team.reads.json` beside it.
This file uses the same validated `{id,endpoint,capabilities}` format as the
connector. Each feature binding contains a tool name, reviewed schema hash,
fixed arguments, items path and field map. Use the exact approved endpoint
and ID. Prepared features appear as **Team connection** choices. Preview a
read, inspect the returned sample and choose **Connect this source**.
Changes to a tool schema suspend that mapping until reviewed.

Adding a capability never grants access to unrelated records. Replacing a
mapping removes its previous cached results. A new account sign-in pauses
existing mappings and detaches personal notes to prevent cross-account reuse.
Review each feature again after changing accounts.
