#!/bin/zsh
# DANDORI in one line, on a Mac that has never seen it:
#
#   curl -fsSL https://raw.githubusercontent.com/KonichiValue/DANDORI/main/bootstrap.sh | zsh
#
# or, once it is there, ~/Projects/DANDORI/bootstrap.sh to update it.
#
# It fetches DANDORI into ~/Projects/DANDORI (or pulls it if it is already there),
# then runs ./install.sh, which builds the app and opens the setup page. Every
# step after that is a button on that page. Safe to run again: it is also how
# DANDORI updates itself.
#
# DANDORI_FROM names another copy of the repo, DANDORI_DIR another folder.

set -euo pipefail

FROM="${DANDORI_FROM:-https://github.com/KonichiValue/DANDORI.git}"
DIR="${DANDORI_DIR:-$HOME/Projects/DANDORI}"

# git and python3 both come with Apple's command line tools on macOS. Without
# them the first call to either opens Apple's installer, so ask plainly instead.
if [[ "$(uname -s)" == Darwin ]]; then
  if ! xcode-select -p >/dev/null 2>&1; then
    print -r -- "DANDORI needs Apple's command line tools (git and python3)."
    print -r -- "An installer window is opening. When it finishes, run this line again."
    xcode-select --install 2>/dev/null || true
    exit 1
  fi
fi

for req in git python3; do
  if ! command -v "$req" >/dev/null 2>&1; then
    print -u2 "DANDORI needs $req on PATH before it can install."
    exit 1
  fi
done

clone_repo() {
  local dest="$1"
  if git clone --depth 1 -- "$FROM" "$dest"; then
    return 0
  fi
  if [[ -z "${DANDORI_FROM:-}" ]]; then
    if command -v gh >/dev/null 2>&1 && gh repo clone KonichiValue/DANDORI "$dest" -- --depth 1; then
      return 0
    fi
    print -r -- "SSH clone failed; trying HTTPS..."
    git clone --depth 1 -- "https://github.com/KonichiValue/DANDORI.git" "$dest"
    return $?
  fi
  return 1
}

if [[ -d "$DIR/.git" ]]; then
  print -r -- "Updating DANDORI in $DIR"
  if ! git -C "$DIR" pull --ff-only; then
    print -u2 "Could not fast-forward $DIR (you may have local changes). Resolve with git and rerun ./install.sh."
    exit 1
  fi
elif [[ -d "$DIR/core" && -x "$DIR/install.sh" ]]; then
  print -r -- "Updating bundled DANDORI in $DIR (preserving clients/)"
  STAGE="$(mktemp -d "${TMPDIR:-/tmp}/dandori-update.XXXXXX")"
  trap 'rm -rf "$STAGE"' EXIT INT TERM
  if clone_repo "$STAGE/repo"; then
    for item in core bin packaging tests .claude .github install.sh bootstrap.sh AGENTS.md CLAUDE.md GEMINI.md GUIDE.md README.md; do
      [[ -e "$STAGE/repo/$item" || -L "$STAGE/repo/$item" ]] && cp -RfP "$STAGE/repo/$item" "$DIR/"
    done
    mkdir -p "$DIR/clients"
    [[ -f "$STAGE/repo/clients/README.md" ]] && cp -f "$STAGE/repo/clients/README.md" "$DIR/clients/README.md"
  else
    print -u2 "Could not download the latest version; reinstalling the local copy in $DIR."
  fi
  rm -rf "$STAGE"
  trap - EXIT INT TERM
else
  [[ -e "$DIR" ]] && { print -u2 "$DIR exists and is not DANDORI. Move it, or set DANDORI_DIR."; exit 1 }
  mkdir -p "${DIR:h}"
  print -r -- "Downloading DANDORI into $DIR"
  clone_repo "$DIR"
fi

exec "$DIR/install.sh"
