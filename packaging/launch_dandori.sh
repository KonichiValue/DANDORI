#!/bin/zsh
# Finder and Installer use the same per-user setup on first launch.
set -euo pipefail
umask 077
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

RUNTIME="${0:A:h}/runtime"
TARGET="${DANDORI_DIR:-$HOME/Projects/DANDORI}"

# /usr/bin/python3 can be a stub when the developer tools aren't installed.
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1; then
  osascript -e 'display dialog "DANDORI needs Python 3.9 or later. Install the Apple Command Line Developer Tools and open DANDORI again." buttons {"OK"} default button "OK" with title "DANDORI Setup"' >/dev/null 2>&1 || true
  xcode-select --install >/dev/null 2>&1 || true
  exit 0
fi

# Never overlay a source checkout with a release. The app can open it as-is.
if [[ -d "$TARGET/core" && ! -f "$TARGET/core/.bundle-version" ]] || [[ -e "$TARGET/.git" ]]; then
  exec "$TARGET/bin/DANDORI" open
fi

# Record completion only after install.sh succeeds. An interrupted launch can
# then retry, even if the application version stayed the same across builds.
if ! cmp -s "$RUNTIME/core/.bundle-revision" "$TARGET/.installed-revision"; then
  mkdir -p "$TARGET" "$TARGET/clients"
  for item in "$RUNTIME"/*(DN:t); do
    [[ -e "$RUNTIME/$item" || -L "$RUNTIME/$item" ]] || continue
    if [[ -L "$TARGET/$item" || "$item" == clients ]]; then
      print -u2 "Cannot install into $TARGET/$item"
      exit 1
    fi
    cp -RfP "$RUNTIME/$item" "$TARGET/"
  done
  chmod +x "$TARGET/install.sh" "$TARGET/bootstrap.sh" "$TARGET/bin/DANDORI" "$TARGET/core/"*.py "$TARGET/core/scripts/"*.sh
  DANDORI_NO_OPEN=1 "$TARGET/install.sh"
  cp "$RUNTIME/core/.bundle-revision" "$TARGET/.installed-revision"
fi

exec "$TARGET/bin/DANDORI" open
