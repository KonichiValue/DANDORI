#!/bin/zsh
# Package DANDORI as a standalone, double-clickable macOS application:
#
#   ./packaging/package_mac.sh
#   DANDORI package
#
# Produces in dist/:
#   - DANDORI.app              Self-bootstrapping macOS app bundle (contains core runtime)
#   - DANDORI-<ver>.dmg        Drag-to-Applications disk image for other Mac users
#   - DANDORI-<ver>.pkg        Standard macOS Installer package (.pkg)
#   - DANDORI-<ver>.zip        Compressed app bundle for Slack or GitHub Releases
#
# Privacy guarantee: only privacy-checked release files are staged into the app bundle.
# Client workspaces (`clients/<client>/`), configs, profiles, boards, docs and
# logs are never included, and this script verifies their absence before building.

set -euo pipefail

REPO="${0:A:h:h}"
cd "$REPO"
export PYTHONPATH="$REPO/core${PYTHONPATH:+:$PYTHONPATH}"

VER="$(python3 -c 'import settings; print(settings.version())')"
VER_LABEL="$(python3 -c 'import settings; print(settings.version_label())')"
APP_NAME="DANDORI"
DIST="${DANDORI_PACKAGE_DIST:-$REPO/dist}"
APP_ONLY=0
case "${1:-}" in
  "") ;;
  --app-only) APP_ONLY=1 ;;
  *) print -u2 "Usage: $0 [--app-only]"; exit 2 ;;
esac
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/dandori-pkg.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT INT TERM

print -r -- "=== Packaging $APP_NAME $VER_LABEL ==="

# 1. Run check.py to ensure no personal config has leaked into tracked files.
print -r -- "1. Running pre-package checks (./core/check.py --quiet)..."
python3 "$REPO/core/check.py" --quiet

# 2. Build icons if needed.
print -r -- "2. Building application icons..."
if [[ ! -f "$REPO/packaging/icon.png" || "$REPO/packaging/make_icon.py" -nt "$REPO/packaging/icon.png" ]]; then
  python3 "$REPO/packaging/make_icon.py" "$REPO/packaging/icon.png" >/dev/null
fi
ICONSET="$STAGE/icon.iconset"
mkdir -p "$ICONSET"
for s in 16 32 64 128 256 512 1024; do
  sips -z $s $s "$REPO/packaging/icon.png" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null 2>&1
done
for s in 16 32 128 256 512; do
  cp "$ICONSET/icon_$((s * 2))x$((s * 2)).png" "$ICONSET/icon_${s}x${s}@2x.png" 2>/dev/null || true
done
if ! iconutil -c icns "$ICONSET" -o "$REPO/packaging/icon.icns" 2>/dev/null; then
  python3 - "$ICONSET" "$REPO/packaging/icon.icns" <<'PY'
import struct, sys
from pathlib import Path
chunks = []
for size, tag in [(16,b"icp4"),(32,b"icp5"),(64,b"icp6"),(128,b"ic07"),(256,b"ic08"),(512,b"ic09"),(1024,b"ic10")]:
    raw = (Path(sys.argv[1]) / f"icon_{size}x{size}.png").read_bytes()
    chunks.append(tag + struct.pack(">I", 8+len(raw)) + raw)
data = b"".join(chunks)
Path(sys.argv[2]).write_bytes(b"icns" + struct.pack(">I", 8+len(data)) + data)
PY
fi
for s in 192 512; do
  sips -z $s $s "$REPO/packaging/icon.png" --out "$REPO/packaging/icon-$s.png" >/dev/null 2>&1
done

# 3. Assemble the self-contained DANDORI.app bundle.
print -r -- "3. Assembling standalone $APP_NAME.app..."
mkdir -p "$DIST"
APP_BUNDLE="$DIST/$APP_NAME.app"
if [[ -e "$APP_BUNDLE" && ! -f "$APP_BUNDLE/Contents/Info.plist" ]]; then
  print -u2 "Unexpected output directory $APP_BUNDLE"
  exit 1
fi
rm -rf "$APP_BUNDLE"

# A native universal launcher avoids AppleScript compilation, quoting paths
# through a command string and the need for automation permissions on launch.
RESOURCES="$APP_BUNDLE/Contents/Resources"
mkdir -p "$RESOURCES" "$APP_BUNDLE/Contents/MacOS"
cat > "$STAGE/launcher.c" <<'C'
#include <limits.h>
#include <mach-o/dyld.h>
#include <string.h>
#include <unistd.h>

int main(void) {
    char path[PATH_MAX];
    uint32_t capacity = sizeof(path);
    if (_NSGetExecutablePath(path, &capacity) != 0) return 1;
    char *name = strrchr(path, '/');
    if (!name) return 1;
    *name = '\0';
    if (strlcat(path, "/../Resources/launch_dandori.sh", sizeof(path)) >= sizeof(path)) return 1;
    execl("/bin/zsh", "zsh", "-f", path, (char *)0);
    return 1;
}
C
clang -arch arm64 -arch x86_64 -mmacosx-version-min=11.0 -Os -Wall -Werror \
  "$STAGE/launcher.c" -o "$APP_BUNDLE/Contents/MacOS/DANDORI"
cp "$REPO/packaging/icon.icns" "$RESOURCES/DANDORI.icns"
python3 "$REPO/packaging/stage_runtime.py" "$RESOURCES/runtime" "$VER"
cp "$RESOURCES/runtime/packaging/launch_dandori.sh" "$RESOURCES/launch_dandori.sh"
chmod +x "$RESOURCES/launch_dandori.sh"
python3 - "$APP_BUNDLE/Contents/Info.plist" "$VER" <<'PY'
import os, plistlib, re, sys
from pathlib import Path
build = os.environ.get("DANDORI_BUILD_NUMBER") or sys.argv[2]
if not re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,2}){0,2}", build):
    raise SystemExit("Invalid DANDORI_BUILD_NUMBER")
Path(sys.argv[1]).write_bytes(plistlib.dumps(dict(
    CFBundleIdentifier="local.dandori.app", CFBundleName="DANDORI",
    CFBundleExecutable="DANDORI", CFBundleIconFile="DANDORI.icns",
    CFBundlePackageType="APPL", CFBundleShortVersionString=sys.argv[2],
    CFBundleVersion=build, LSMinimumSystemVersion="11.0",
    LSUIElement=True, NSHighResolutionCapable=True,
)))
PY

# Keep the parent scratch directory private. A root-installed app must be readable
# by the person launching it. Only the validated, client-free bundle is shared.
chmod -R go+rX,go-w "$APP_BUNDLE"

# Local staging only. An ad-hoc signature is not trusted for distribution.
codesign --force --sign - --options runtime "$APP_BUNDLE"
codesign --verify --deep --strict "$APP_BUNDLE"
if (( APP_ONLY )); then
  print -r -- "Staged $APP_BUNDLE (not for distribution)"
  exit 0
fi

# 4. Build the drag-and-drop Disk Image (.dmg)
DMG_PATH="$DIST/$APP_NAME-$VER.dmg"
DMG_DIR="$STAGE/dmg"
mkdir -p "$DMG_DIR"
cp -R "$APP_BUNDLE" "$DMG_DIR/$APP_NAME.app"
ln -s /Applications "$DMG_DIR/Applications"
rm -f "$DMG_PATH"
print -r -- "4. Building disk image: ${DMG_PATH#$REPO/}..."
if ! hdiutil create -volname "$APP_NAME $VER" -srcfolder "$DMG_DIR" -ov -format UDZO "$DMG_PATH" >/dev/null; then
  print -u2 "Disk image unavailable. Continuing with Installer and ZIP."
fi

# 5. Build the macOS Installer Package (.pkg)
PKG_PATH="$DIST/$APP_NAME-$VER.pkg"
PKG_ROOT="$STAGE/pkgroot"
# The package only places the app in Applications. Its first launch owns
# per-user setup, even on managed Macs with no console user at install time.
mkdir -p "$PKG_ROOT/Applications"
cp -R "$APP_BUNDLE" "$PKG_ROOT/Applications/$APP_NAME.app"
rm -f "$PKG_PATH"
print -r -- "5. Building macOS installer package: ${PKG_PATH#$REPO/}..."
pkgbuild --root "$PKG_ROOT" --identifier "com.DANDORI.app" --version "$VER" --install-location "/" "$PKG_PATH" >/dev/null

# 6. Build the compressed .zip archive
ZIP_PATH="$DIST/$APP_NAME-$VER.zip"
rm -f "$ZIP_PATH"
print -r -- "6. Building zip archive: ${ZIP_PATH#$REPO/}..."
ditto -c -k --sequesterRsrc --keepParent "$APP_BUNDLE" "$ZIP_PATH"

print -r -- ""
print -r -- "Local test builds only. For distribution, follow packaging/RELEASE.md:"
[[ -f "$DMG_PATH" ]] && print -r -- "  • dist/$APP_NAME-$VER.dmg   (drag DANDORI.app to Applications)"
print -r -- "  • dist/$APP_NAME-$VER.pkg   (double-click macOS Installer wizard)"
print -r -- "  • dist/$APP_NAME-$VER.zip   (local testing only)"
print -r -- "  • dist/$APP_NAME.app        (self-bootstrapping application bundle)"
