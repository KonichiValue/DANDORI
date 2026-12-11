#!/bin/zsh
# Put the list one click away: a Dock app, and `DANDORI` in the terminal.
#
#   ./install.sh
#
# Both point at this checkout, so nothing is copied and nothing goes stale.
# Run it again after pulling; it is safe to repeat.
#
# On a fresh copy it needs no answers first: it installs with the defaults and
# opens the setup page, where every other step is a button. DANDORI_NO_OPEN=1
# skips opening it, which is how the setup page itself runs this.

set -euo pipefail

DIR="${0:A:h}"
cd "$DIR"
BIN="$HOME/.local/bin"
USER_PATH=":$PATH:"
export PATH="$BIN:/opt/homebrew/bin:/usr/local/bin:$PATH"
export PYTHONPATH="$DIR/core${PYTHONPATH:+:$PYTHONPATH}"

command -v python3 >/dev/null 2>&1 || {
  print -r -- "python3 is missing. Run: xcode-select --install, then this again."
  exit 1
}

NAME="$(python3 -c 'import settings; print(settings.desk_name())')"
VER="$(python3 -c 'import settings; print(settings.version_label())')"
CMD="$(python3 -c 'import settings; print(settings.command())')"
PORT="$(python3 -c 'import settings; print(settings.port())')"
LOGS_DIR="$(python3 -c 'import settings; print(settings.LOGS_DIR)')"
CFG_PATH="$(python3 -c 'import settings; print(settings.CONFIG)')"
APP="$HOME/Applications/$NAME.app"

mkdir -p "$BIN" "$HOME/Applications" "$LOGS_DIR"

chmod +x "$DIR/install.sh" "$DIR/bootstrap.sh" "$DIR/bin/DANDORI" "$DIR/core/"*.py "$DIR/core/scripts/"*.sh "$DIR/packaging/make_icon.py"
[[ -f "$DIR/packaging/package_mac.sh" ]] && chmod +x "$DIR/packaging/package_mac.sh"

# Wire the local DANDORI MCP server + MCP App (`ui://dandori/board`) and `/dandori`
# slash command into Cursor, Claude Code (`~/.claude.json`), and Claude Desktop
# so `/dandori [job] [draft]` and 1-click Open buttons work everywhere out of the box.
python3 - "$DIR" <<'PY'
import json
import shutil
import sys
from pathlib import Path

repo_dir = Path(sys.argv[1])
py_cmd = shutil.which("python3") or "/usr/bin/python3"
mcp_path_env = f"{Path.home() / '.local/bin'}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
entry = {
    "command": py_cmd,
    "args": [str(repo_dir / "core/mcp_server.py")],
    "env": {"PATH": mcp_path_env},
}
targets = [
    repo_dir / ".cursor/mcp.json",
    Path.home() / ".cursor/mcp.json",
    Path.home() / ".claude.json",
]
# Every Claude desktop profile, not just the consumer one: an enterprise build
# runs as "Claude-3p" with its own config, and its Code tab starts the CLI with
# --strict-mcp-config built from that file alone, so a profile left out here
# opens sessions with no dandori tools and no board widget.
support = Path.home() / "Library/Application Support"
for claude_dir in sorted([support / "Claude", *support.glob("Claude-*")]):
    if claude_dir.is_dir():
        targets.append(claude_dir / "claude_desktop_config.json")


def atomic_write_json(path: Path, payload: dict, private: bool = False) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if private:
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
    tmp.replace(path)


for mcp_file in targets:
    mcp_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        cur = json.loads(mcp_file.read_text(encoding="utf-8")) if mcp_file.exists() else {}
    except Exception:
        cur = {}
    if not isinstance(cur, dict):
        cur = {}
    servers = cur.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        cur["mcpServers"] = servers
    mcp_entry = dict(entry)
    if mcp_file.name == ".claude.json":
        mcp_entry["type"] = "stdio"
    servers["dandori"] = mcp_entry
    atomic_write_json(mcp_file, cur, private=(mcp_file == Path.home() / ".claude.json"))

cmd_src = repo_dir / ".claude/commands/dandori.md"
if cmd_src.exists():
    for dest in (
        repo_dir / ".cursor/commands/dandori.md",
        Path.home() / ".cursor/commands/dandori.md",
        Path.home() / ".claude/commands/dandori.md",
    ):
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(cmd_src, dest)

for claude_cfg in (
    repo_dir / ".claude/settings.local.json",
    Path.home() / ".claude/settings.json",
):
    if claude_cfg.name == "settings.json" and not claude_cfg.exists():
        continue
    claude_cfg.parent.mkdir(parents=True, exist_ok=True)
    try:
        lc = json.loads(claude_cfg.read_text(encoding="utf-8")) if claude_cfg.exists() else {}
    except Exception:
        lc = {}
    if not isinstance(lc, dict):
        continue
    perms = lc.get("permissions")
    if not isinstance(perms, dict):
        perms = {}
        lc["permissions"] = perms
    allow = perms.get("allow")
    if not isinstance(allow, list):
        allow = []
        perms["allow"] = allow
    if "mcp__dandori__*" not in allow:
        allow.append("mcp__dandori__*")
        atomic_write_json(claude_cfg, lc, private=(claude_cfg == Path.home() / ".claude/settings.json"))
PY

# `DANDORI` always, and the owner's own word for it as well when they chose one.
typeset -U words=(DANDORI "$CMD")
for word in $words; do
  [[ "$word" == */* || -z "$word" ]] && continue
  ln -sf "$DIR/bin/DANDORI" "$BIN/$word"
  print -r -- "linked $BIN/$word"
done
if [[ "$USER_PATH" != *":$BIN:"* ]]; then
  ZSHRC="$HOME/.zshrc"
  if [[ ! -f "$ZSHRC" ]] || ! grep -q '\.local/bin' "$ZSHRC" 2>/dev/null; then
    if [[ -s "$ZSHRC" ]] && [[ "$(tail -c 1 "$ZSHRC" 2>/dev/null | wc -l | tr -d ' ')" == "0" ]]; then
      print -r -- "" >> "$ZSHRC"
    fi
    print -r -- 'export PATH="$HOME/.local/bin:$PATH"' >> "$ZSHRC"
    print -r -- "added ~/.local/bin to PATH in ~/.zshrc"
  fi
fi

# Icon: drawn here rather than shipped as a binary blob in the repo.
# Skip regenerating if packaging/icon.png is already newer than make_icon.py.
if [[ ! -f "$DIR/packaging/icon.png" || "$DIR/packaging/make_icon.py" -nt "$DIR/packaging/icon.png" ]]; then
  python3 "$DIR/packaging/make_icon.py" "$DIR/packaging/icon.png" >/dev/null
fi

if [[ "$(uname -s)" == Darwin ]] && command -v sips >/dev/null 2>&1; then
  ICON_TMP="$(mktemp -d "${TMPDIR:-/tmp}/dandori-icon.XXXXXX")"
  trap 'rm -rf "$ICON_TMP"' EXIT INT TERM
  ICONSET="$ICON_TMP/icon.iconset"
  mkdir -p "$ICONSET"
  for s in 16 32 64 128 256 512 1024; do
    sips -z $s $s "$DIR/packaging/icon.png" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null 2>&1 || true
  done
  # Retina names macOS expects alongside the plain ones.
  for s in 16 32 128 256 512; do
    cp "$ICONSET/icon_$((s * 2))x$((s * 2)).png" "$ICONSET/icon_${s}x${s}@2x.png" 2>/dev/null || true
  done
  if command -v iconutil >/dev/null 2>&1; then
    iconutil -c icns "$ICONSET" -o "$DIR/packaging/icon.icns" 2>/dev/null \
      || print -r -- "could not build the icns, the app will use the generic icon"
  fi
  rm -rf "$ICON_TMP"
  trap - EXIT INT TERM

  # The two sizes the web manifest points at, so Chrome has an icon to give the
  # installed app instead of falling back to its own logo.
  for s in 192 512; do
    sips -z $s $s "$DIR/packaging/icon.png" --out "$DIR/packaging/icon-$s.png" >/dev/null 2>&1 || true
  done
fi

# osacompile rather than a hand-rolled bundle: LaunchServices refuses to open a
# bare script bundle on this macOS, and this one comes out signed and valid.
# Skip creating a duplicate in ~/Applications when /Applications/$NAME.app was
# already installed from the .dmg or .pkg.
if [[ "$(uname -s)" == Darwin ]]; then
  if [[ -d "/Applications/$NAME.app" && ! -d "$APP" ]]; then
    xattr -dr com.apple.quarantine "/Applications/$NAME.app" 2>/dev/null || true
    print -r -- "using /Applications/$NAME.app ($VER)"
  elif command -v osacompile >/dev/null 2>&1; then
    rm -rf "$APP"
    APPLESCRIPT="$(python3 - "$DIR" <<'PY'
import os, shlex, sys
cmd = shlex.quote(os.path.join(sys.argv[1], "bin", "DANDORI")) + " open"
escaped = cmd.replace("\\", "\\\\").replace('"', '\\"')
print(f'do shell script "{escaped}"')
PY
)"
    osacompile -o "$APP" -e "$APPLESCRIPT"
    [[ -f "$DIR/packaging/icon.icns" ]] && cp "$DIR/packaging/icon.icns" "$APP/Contents/Resources/applet.icns"
    xattr -dr com.apple.quarantine "$APP" 2>/dev/null || true
    touch "$APP"
    print -r -- "built $APP ($VER)"
  fi
fi

# Keep the page server up from login on macOS, so an installed web app always finds it.
if [[ "$(uname -s)" == Darwin ]]; then
  pkill -f "serve.py --port $PORT" 2>/dev/null || true
  sleep 1
  if python3 "$DIR/core/launchd.py" on serve; then
    print -r -- "page server running on http://127.0.0.1:$PORT/"
  else
    print -r -- "could not load the page server agent, start it with: $CMD open"
  fi

  # The fold-in of the main standup's notes, as it ends on its days. Not before
  # the setup questions are answered: until then there is no standup to fold in.
  if [[ -f "$CFG_PATH" ]]; then
    python3 "$DIR/core/launchd.py" on post || print -r -- "could not load the post-standup agent"
    python3 "$DIR/core/launchd.py" on doctor || print -r -- "could not load the proactive doctor agent"
  fi
else
  print -r -- "skipped macOS app bundle and launchd agents (start the server with: $CMD open)"
fi

if [[ -z "${DANDORI_NO_OPEN:-}" ]]; then
  print -r -- ""
  print -r -- "Opening $NAME."
  "$DIR/bin/DANDORI" open || true
fi

print -r -- ""
print -r -- "  $CMD            open the page and see where you are"
print -r -- "  $CMD refresh    go and see what moved (the first one builds the board)"
print -r -- "  $CMD 4          finish item 4"
print -r -- "  $CMD scripts    list client workflow scripts"
print -r -- "  $CMD package    build distributable macOS .dmg / .pkg / .zip"
print -r -- "  $CMD morning    sweep every weekday morning (optional, spends tokens)"
