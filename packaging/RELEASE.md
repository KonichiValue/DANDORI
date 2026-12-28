# Release DANDORI for macOS

For DANDORI 2 see [the native release process](#native-window-and-managed-service).

## Legacy launcher


Use a clean checkout, full Xcode and your own Apple Developer team with cloud-managed Developer ID access.
Set `TEAM_ID` and `BUNDLE_ID` to your team ID and unique reverse-domain identifier.
Choose a new folder outside this checkout for each submission.

```sh
python3 packaging/release_mac.py submit "$HOME/DANDORI-release" "$TEAM_ID" "$BUNDLE_ID"
python3 packaging/release_mac.py export "$HOME/DANDORI-release"
```

The first command sends the app to Apple. If processing continues, retry only the second command.
Export checks the extracted ZIP with Gatekeeper, Developer ID, the hardened runtime and Apple's ticket.
Test the ZIP on a clean Mac before publishing. Never distribute local test builds or signing credentials.

## Native window and managed service

Use [the Tauri build instructions](../desktop/README.md) to assemble and
exercise the combined app. It has a distinct identifier. The legacy Mac
release commands above and the standalone update feeds below target other
bundles. Never point the combined app at those feeds.

Increment `MAC_BUILD` in `desktop/package.py` for each distributed Mac build.
Keep the Tauri, shell and engine versions identical. A final release after
a prerelease also needs a higher build number.

### Build, submit and publish the native Mac release

Use an Apple silicon Mac with Xcode, Rust, GitHub CLI and the
[desktop build dependencies](../desktop/README.md). Set `WORK` to an unused
private location outside the checkout and `TEAM` to the ten-character Apple
team identifier. Set `SPARKLE` to the official 2.11.1 tar.xz and `TOOLS` to
its extracted bin directory. Verify the archive digest against
`desktop/sparkle.py` before running any tools. Once per channel, create the
signing key with `"$TOOLS/generate_keys" --account app.dandori.native.updates`.
Keep the private key in the signing Mac's Keychain. Never log it or put
it in source control. Preserve the same key across releases.

Run local tests before any submission. The prepare command builds a local candidate without contacting Apple.
The upload command submits that same archive after review.

```sh
DANDORI_TEST_SPARKLE_BIN="$TOOLS" python3 desktop/verify_public_release.py
python3 desktop/verify_release_mac.py
python3 desktop/verify_install.py
python3 desktop/release_mac.py "$WORK" --team "$TEAM" prepare --sparkle-archive "$SPARKLE"
```

With release approval, upload once. The tool rechecks source fingerprints,
scans for client data and invokes Xcode cloud signing. Only the
archive goes to Apple. The build receipt stays outside the archive. Retry
**verify** while Apple is processing. Keep the original directory, team,
checkout and update key unchanged.

```sh
python3 desktop/release_mac.py "$WORK" --team "$TEAM" upload
python3 desktop/release_mac.py "$WORK" --team "$TEAM" verify
```

Verification checks Developer ID, hardened runtime, Gatekeeper and stapling.
It boots the exported helper in disposable homes and tests saved work and
attachment to an existing service. Test the verified app on a clean Mac and
check provider sign-in, offline recovery, edits and update behavior before
promoting. Set `PUBLIC_SHA` and `INTERNAL_SHA` to the reviewed GitHub commits
that contain these exact runtime inputs. The publisher does not push source.

```sh
python3 desktop/release_mac.py "$WORK" --team "$TEAM" publish --sparkle-bin "$TOOLS" --commits "$PUBLIC_SHA" "$INTERNAL_SHA"
```

Set `DANDORI_INTERNAL_REPO` and `DANDORI_INTERNAL_ID` to your approved internal mirror and its numeric GitHub ID.
The publisher checks both repository identities and visibilities before
upload. It signs the ZIP and feed, compares the asset hashes on GitHub and
promotes the public draft. It checks both anonymous downloads through the
real update URLs before promoting the identical internal assets. A mismatch
halts promotion. A retry can resume a matching draft and never overwrites
the assets of a published release. Inspect any incomplete draft first.

If the anonymous download check fails after publication, the publisher keeps
the original signed ZIP and appcast in the private directory printed in the
log. Set `ASSETS` to that directory. Use the matching checkout to retry just
the checks without signing again or changing GitHub.

```sh
python3 desktop/release_mac.py "$WORK" --team "$TEAM" verify-public --assets "$ASSETS" --commit "$PUBLIC_SHA"
```

This compares local hashes with the latest release, checks the tag and build
inputs, and fetches both public URLs without credentials. Only use files
whose signatures were verified during preparation.

### Switch a managed Mac to the signed release

Use the checkout registered with the existing LaunchAgent. Keep its working
directory, plugin, scheduled jobs and a verified workspace backup. Save all
edits, close DANDORI and any desk tabs, and leave the service running.
Older services cannot report unsaved browser drafts. Run these commands
as the signed-in user from the matching checkout.

```sh
python3 desktop/verify_install.py
python3 desktop/install_verified.py /path/to/export/DANDORI.app --team TEAM_ID
```

The first command runs offline tests in disposable homes. The second requires
a final signed and stapled release with matching version, build, adapters,
protocol and workspace assets. It refuses a stale or busy service, checks
the app in `~/Applications`, and retains the previous app and registration
in a private rollback directory. It restarts only the existing LaunchAgent,
then checks for a new boot, the expected native build and a working workspace.
A failed launch restores the previous app and worker selection. If the
replacement service has become busy, let it finish before restarting it.
Confirm that the installed window shows the same board and history.

The installer leaves checkout code and client files in place. It cannot
reconstruct a previous checkout from a running service. A source rollback
starts the code currently on disk. An existing native registration must
still validate against the checkout to support rollback.

For a worker-only rehearsal, `python3 core/native_runtime.py --stage /path/to/DANDORI.app --team TEAM_ID`
pins a verified private copy for the next launch. `python3 core/native_runtime.py --status`
shows the selection and `python3 core/native_runtime.py --disable` restores
the source backend for the next managed restart. These commands do not
restart the service. Never start a second scheduler.

Before release, verify the nested worker and outer app signatures, the
exact submitted build, update and rollback using the same native identity,
and a clean install on each supported OS. For an existing delivery setup,
verify all source grants, unsent drafts, scripts, calendar and history,
then run the five-working-day pilot with a single scheduler before switching.
Keep the previous application and workspace backup available for rollback.

## Standalone desktop preview for macOS and Windows

The desktop preview includes the Python runtime, timezone data, Today, the
local server and encrypted transfer. Build on each target architecture. A
native build is required for each OS. This path is independent of the
existing signed delivery desk release above. Neither path publishes a build.

Use a fresh virtual environment with Python 3.12 or 3.13 and a current patched
SQLite runtime. Install the desktop build dependencies in that environment.

```sh
python -m pip install pyinstaller==6.19.0 tzdata cryptography
python tests/portable.py
python tests/workspace_transfer.py
python packaging/build_desktop.py --http-smoke
```

Use `--output <new directory>` for a second build. The builder always uses a
fresh stage, the release inventory and the privacy scan. Its offline smoke test
opens a temporary workspace, creates a task, verifies encrypted transfer and
renders the board. The HTTP smoke also checks the workspace assets, local API
and authenticated quit. The GitHub Actions desktop workflow exercises Mac and
Windows on separate runners without publishing binaries.

- On Mac, a registered DANDORI LaunchAgent retains ownership of its workspace.
  A normal launch verifies the service against its local session marker and
  reopens that desk. An unavailable or mismatched owner stops the launch.
  Use `--check-owner` to test this path without opening a window. The service
  version stays unchanged. Use the source checkout for its MCP and transfer
  commands. Separate packaged tools use their own private storage.
  With no existing LaunchAgent, the standalone workspace lives in
  `~/Library/Application Support/DANDORI/clients/`.
- On Windows keep the whole `dist/desktop/DANDORI` folder together and open
  `DANDORI.exe`. Data lives in `%LOCALAPPDATA%\DANDORI\clients\`.
- Running the app opens Today in the default browser. Closing the tab keeps the
  worker active. Launch the app again to reopen it. Use **Settings → Quit
  DANDORI** to stop it. The worker runs while signed in and awake.
- The installation has its own data directory. It never imports another
  installation automatically. Connect only authorised accounts. See
  [the connector guide](../CONNECTORS.md). Use the executable with `--mcp`
  for a local assistant that supports a stdio server.
- These are engineering previews. Do not bypass Gatekeeper or SmartScreen.
  Verify application signing, Mac notarization, installation policy and a
  clean-machine test before external distribution. The classic delivery
  setup still relies on its Mac-only CLI and launch agents.

## Moving work to a new computer

Use one active device at a time. Check your organisation permits transferring
the workspace, then quit DANDORI on both devices. Run restore **before first
launch** on the target. Existing workspaces are never overwritten.

1. In an interactive terminal on the original computer, export to a **new**
   file. The combined Mac app uses the registered delivery workspace when
   present. It refuses to restore over a managed desk. Use the installed
   bundle name in the following example.

   ```sh
   "/Applications/DANDORI Preview.app/Contents/MacOS/DANDORI" --transfer export "$HOME/desk.dandori"
   ```

2. Save the generated transfer key separately in your password manager.
   The key is displayed once. Keep it out of chat, shell arguments and logs.
   Transfer the encrypted file through an approved channel.
3. In PowerShell in the destination app directory, run the following and
   paste the key at the hidden prompt.

   ```powershell
   .\DANDORI.exe --transfer restore "$HOME\desk.dandori"
   ```

   For the native Windows package, use `.\engine\DANDORI.exe` in PowerShell
   for an interactive console. For the opposite direction, swap `export`
   and `restore`. A source checkout
   can also use `python core/workspace_transfer.py export <file>` and
   `python core/workspace_transfer.py restore <file>` after installing
   `cryptography`. Stop that checkout's background jobs before exporting.
4. Verify job IDs, tasks and notes. Sign in to sources afresh. Explicitly
   re-enable sync, sharing and AI after reviewing the new account permissions.
   Keep the old installation paused until verification succeeds.

The encrypted file covers the current legacy board with its permanent job
numbers, linked notes and archive flags for active jobs, local tasks, personal notes, their preceding edits and presentation
preferences. Notes from external records become detached local notes. External
source caches, grants, connection bindings, configurations, executable plugins,
calendar files, conversations, logs and historical backup files stay behind.
Private content in the board itself or in notes still travels. The board is
mirrored into Today. Legacy delivery integrations need separate setup.
Use only transfer files and keys you trust. Fernet authenticated encryption
uses an independent random key for each export. Exports are capped at 64 MiB
before encryption. The local SQLite backup in Settings is a private recovery
copy on the current computer. Only the transfer command creates a portable
encrypted file.

## Signed Windows releases with automatic updates

For Windows 11 and later, use Windows App Installer with a stable private HTTPS
feed. This is an optional release path. Standalone folders and individual MSIX
files do not enrol users in the feed. An organisation's App Installer policy may
limit automatic updates.

On a Windows build machine install the desktop dependencies above and the
Windows SDK including MakeAppx and SignTool. Use an existing trusted signing
certificate in the release user's personal certificate store. Set the release
variables to the approved publisher information, HTTPS feed directory,
certificate thumbprint and HTTPS RFC 3161 timestamp service. The publisher must
match the signing certificate subject exactly.

```powershell
python packaging/windows_msix.py --output dist/windows-release `
  --base-url $env:DANDORI_WINDOWS_RELEASE_URL `
  --publisher $env:DANDORI_WINDOWS_CERT_SUBJECT `
  --display-publisher $env:DANDORI_WINDOWS_PUBLISHER_NAME `
  --thumbprint $env:DANDORI_WINDOWS_CERT_THUMBPRINT `
  --timestamp-url $env:DANDORI_WINDOWS_TIMESTAMP_URL
```

The builder creates a fresh desktop payload, runs the packaged HTTP smoke test,
builds an architecture-specific MSIX, applies a timestamped SHA-256 signature
and verifies the trust chain. The certificate thumbprint selects a certificate.
Private keys remain in the signing provider. The builder does not upload files.
Use `--pack-only` without certificate options to validate a local unsigned CI
package. This mode cannot emit an App Installer feed.

1. Keep package identity, publisher and feed URL stable for each channel and
   architecture. The default identity is `DANDORI.Desktop.Preview`. Choose a
   different `--identity` before the first stable deployment. The package
   version defaults to the app version plus a fourth component of zero. Use a
   strictly larger fourth component with `--version` to reissue the same app
   version.
2. After review, publish the signed versioned MSIX to the approved HTTPS
   directory first. Confirm its download and signature before atomically
   replacing the matching `.appinstaller` XML. Protect write access to both.
   Serve the feed with revalidation and preserve previous package files.
3. Test a fresh installation from the `.appinstaller` file on a managed PC.
   Publish a higher version to a test feed and verify an upgrade retains tasks
   and notes. Start-menu launches request a check at most once every four
   hours. Windows also schedules background checks roughly every eight hours.
   The profile requests no prompts, forced restarts or downgrades.
4. If a release fails, pause rollout and issue the corrected application with a
   higher version. Windows can defer installation while the app is running.
   Users can quit DANDORI from Settings to let a pending update finish.

Microsoft references include [update behaviour](https://learn.microsoft.com/en-us/windows/msix/app-installer/update-settings),
[App Installer files](https://learn.microsoft.com/en-us/windows/msix/app-installer/how-to-create-appinstaller-file)
and [package manifests](https://learn.microsoft.com/en-us/windows/msix/desktop/desktop-to-uwp-manual-conversion).

## Signed updates for macOS

Native releases use Sparkle 2.11.1 and the signed appcast at
`https://github.com/KonichiValue/DANDORI/releases/latest/download/dandori-appcast.xml`.
Preview and fixture apps do not poll this channel. The public release
marked latest must include the signed feed for the updater to work.

Settings shows the installed version, a manual check and the automatic
check preference. The default interval is six hours. On a standalone Mac,
the user chooses when to install. The app checks for unfinished work before
relaunching. A Mac attached to a separately managed service receives a
release notice and requires the coordinated installation above.

Test two signed builds, interrupted downloads, tampered feeds, unsaved
edits and successful reopening before rollout. Recover from a bad release
with a corrected, higher build number.

[Integration](https://sparkle-project.org/documentation/) ·
[Signed feeds and configuration](https://sparkle-project.org/documentation/customization/)
