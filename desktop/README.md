# DANDORI native desktop

The standalone preview opens Today. Press ⌘/Ctrl + 1, 2, 3 or 4 for Today,
Meeting scripts, Milestones or Week. The Rust worker returns a compact ticket index
and loads the selected ticket on demand. Both reads use the same board
revision. Stale moves fail until the new ticket has loaded.

Tauri 2 owns the window, menu, navigation policy and service launch. For a standalone native
workspace, the Rust service in `engine/` owns the Today SQLite database.
It commits edits, private notes, drafts mirrored from the delivery desk,
preferences, review state, connector checkpoints, retries and sync leases.
It also creates integrity-checked SQLite backups. An existing registered
service keeps its original backend.

For Today moves the worker opens the board next to its database, checks
the expected revision and file contents, then atomically replaces the
selected job and any changed proposed ticket status. Other tickets keep
their original bytes. Rust saves the exact verified bytes before each
move and Undo. A failed recovery copy stops the edit. The host holds the
shared writer lock and retains single-use Undo records. A concurrent change
invalidates a pending edit and a newer job edit invalidates its Undo.

Rust runs the local HTTP server, serves the embedded Today assets and
checks the request origin, session and body size before dispatch. A private
pipe connects the listener to the existing application commands. The host
can restart a failed listener on the same port. It discards late responses
and never retries an edit after an uncertain commit.

Rust also handles concurrent board merges, validates MCP reads and mapped
records, runs HTTPS transport and manages the OAuth callback and token
exchange. Up to three due reads can run together. An expired provider cursor
allows one immediate rebuild. Subsequent failures back off. The scheduler
considers all calendar events when bringing meeting note checks forward.
The worker builds the reviewed AI packet in the same transaction that reads
its source and permissions. The isolated reviewer checks the returned
source, revision and quotation. For a delivery handoff, the worker selects
one ticket or job from the verified board. It omits unrelated draft bodies
and historical research, retaining the dates used for staleness checks.
Week uses the same cached revision to match meeting evidence to tickets.
A calendar-only change invalidates the displayed week independently.

The [Rust credential library](vault/README.md) opens the existing Keychain
or Credential Manager namespace in process. A missing or incompatible library
prevents native startup before any credential is read.

Python still hosts application routes, offline report rendering, the shared
writer lock, non-Today recovery copies, client plugins,
timezone conversion, agent orchestration and the Fernet encryption envelope.
Rust validates, snapshots and restores native transfer records. The Python
store provides a reference implementation and a read-only MCP view. The
TypeScript reader is a separate comparison tool.

## How the native workspace handles changes

- The delivery desk and Today share one file observer. On macOS it watches
  directory events, including atomic file replacement. Other systems use a
  shared metadata check. Clients keep separate cursors and recheck after
  sleep, reconnect or a missed signal. A receipt can wake Today without an
  edit in SQLite. External delivery writes wake the background mirror even
  when no window is open.
- The private storage worker receives bounded requests over inherited pipes. It
  cannot accept SQL, a second database path or a backup destination. The
  adapter checks workspace identity on restart and never retries an
  ambiguous write. Closing the parent pipe stops the worker.
- A committed write wakes waiting Today windows through a local, authenticated
  request. Idle subscribers reconcile every 20 seconds. Extra windows fall
  back to periodic checks. The delivery desk retains its own update loop.
- Each delta and its revision are read in one transaction. Stale cursors
  trigger a new snapshot. An unverified delivery projection blocks edits
  and the UI labels the saved view. Draft text is requested on demand.
- Acknowledgements include the visible IDs and revision at render time.
  New replies and hidden updates stay unread. A single click reviews
  at most 500 changes. Local timing checks and notifications run without AI.
  Calendar retrieval may use a configured agent if no direct read is mapped.
- Each worker caches one parsed board when the uncompressed source is at
  most 8 MiB. The SQLite transaction verifies the expected signature before
  every ticket or draft read. A new revision replaces that cache. The date
  filter is recomputed for the workspace day, even when the file is unchanged.
- The schema stays compatible with the previous store. Run comparisons
  against disposable profiles. Keep live delivery data out of build inputs.

## Publish a Mac update

On a Mac with Xcode signing access, the existing Sparkle signing key and GitHub access, push the reviewed source to main first. Use a fresh staging path outside the checkout for each version.

```sh
python3 -B desktop/release_mac.py "$STAGING" --team "$TEAM" deliver --sparkle-archive "$SPARKLE_ARCHIVE" --sparkle-bin "$SPARKLE_BIN"
```

Add `--private-mirror OWNER/REPO NUMERIC_ID` for a private release mirror. The internal review branch stays separate. Add `--check-only` to compare the repository identities and main branch files without building or publishing. The full command pins the matching commits, builds once, submits to Apple, waits for notarization, signs and publishes the update, and verifies the public downloads. It uses the same protection against duplicate submissions as `resume`. Xcode and Keychain may still require sign-in or approval.

## Resume a Mac release

Ticket edits, new comments and sync results use the running service. Batch application code changes into a tested release. From a clean checkout, use a fresh private staging path outside the checkout for each new build.

```sh
python3 -B desktop/release_mac.py "$STAGING" --team "$TEAM" resume --sparkle-archive "$SPARKLE_ARCHIVE"
```

The command prepares the archive, reserves a single upload, waits up to 30 minutes for the Apple processing response and runs signed verification. Repeat it with the same folder to continue an interrupted export. An uncertain upload keeps its reservation. Check Xcode Organizer before starting another submission. Signing, Keychain approval, managed installation and publishing retain their existing checks.

## Build and verify

On the target OS use Rust, Tauri 2 prerequisites, Node and Python 3.12 or 3.13.
From the repository root with a clean virtual environment, run

```sh
python -m pip install pyinstaller==6.19.0 tzdata cryptography
cd desktop
npx --yes --package typescript@5.9.3 tsc -p .
cargo test --locked
cargo test --locked --manifest-path engine/Cargo.toml --target-dir target
cargo build --locked --release --manifest-path engine/Cargo.toml --target-dir target
cargo test --locked --manifest-path vault/Cargo.toml --target-dir target
cargo build --locked --release --manifest-path vault/Cargo.toml --target-dir target
python verify_vault.py target/release
python verify_store.py target/release/dandori-store --benchmark
python verify_assistant.py target/release/dandori-store
python verify_calendar.py target/release/dandori-store
python verify_protocol.py target/release/dandori-store
python verify_handoffs.py
python verify_merge.py target/release/dandori-store
python verify_oauth.py target/release/dandori-store
python verify_transport.py target/release/dandori-store
python verify_freshness.py target/release/dandori-store
python verify_http.py target/release/dandori-store
python verify_runtime.py target/release/dandori-store
cargo clippy --locked --manifest-path engine/Cargo.toml --target-dir target --all-targets -- -D warnings
cargo clippy --locked --all-targets -- -D warnings
cd ..
python desktop/package.py --fixture --output dist/native-test
python desktop/package.py --output dist/native-preview
```

Choose new output directories for repeat builds. Both packages run offline
tests against synthetic profiles. These cover sign-in boundaries, edit
conflicts, delta replay, theme assets, two ways of quitting, repeat launches
and persisted data. Only the fixture package always opens disposable data.
Its scheduler is off. Avoid connecting real accounts in the fixture.

The preview looks for an existing macOS service first, compares its boot
identifier and opens that service's UI. An older service keeps its own
version and feature set. An unrecognised or unavailable registered service
leaves the preview offline. A fresh install runs one standalone engine under
the user's application data directory. Closing the window lets that engine
keep syncing. Use Settings → Quit DANDORI to stop it.

The native Workspace menu also provides Find work, Sync status and Settings.
The gear opens Settings with Theme at the top. The header keeps sync status visible.
Today can follow the original desk theme or have its own appearance. Artwork
comes from the local delivery assets. The build also embeds those assets in
the offline reader.

## Artwork

The source mascot is `packaging/dandori.svg`. On a Mac, run
`swift packaging/prepare_icons.swift` from the repository root to regenerate
the transparent in-app artwork, Windows icons and the white macOS Dock tile.
The installer uses the prepared icons directly. It does not redraw them.

## Read-only comparison

Run `cargo run --locked` in this directory without a bundled worker to open
the sample. Use `cargo run --locked -- --watch /path/to/copy/board.json` to
compare a private copy locally. The CLI flag `--audit` in place of `--watch`
emits only job numbers, states and draft counts. Keep those results private.
Missing files, invalid JSON and duplicate jobs leave the last verified view
in place with a warning.

## Release status

These packages are for local testing. The Mac build uses ad hoc signing.
Check live workflow parity, provider recovery, clean-machine installation,
signed upgrades, rollback and the pilot before replacing an existing app.
Use the native archive and signed export checks before a managed cutover. See [release notes](../packaging/RELEASE.md).

### Verify desktop AI handoffs

Run `python3 desktop/verify_handoffs.py` from the repository root to exercise
the preview and review checks offline. This creates a disposable workspace
with fictional tickets and never opens an assistant.

On a Mac, use `python3 desktop/verify_handoffs.py --open grok-build` to test
one live handoff. Other choices are `claude-desktop`, `claude-code` and
`codex`. This can use paid model quota. Review any incoming prompt in the
target app and send it only if it points to the disposable test directory.
The test waits up to 150 seconds for the assistant to return a random code
through a single file in that directory. It reports an unverified result if
the app only opens, needs approval or cannot write the receipt. ChatGPT uses
copy and paste, so its preview is covered by the offline test.
