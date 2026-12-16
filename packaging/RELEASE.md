# Sign a Mac release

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
