"""Submit once, export without resubmitting, then publish only verified Mac assets."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
import time

import public_release as release
from public_release import package, require, settings, sparkle

# Numeric identities guard against a transfer or a renamed repository.
CHANNELS = (("KonichiValue/DANDORI", 1353082233, "public"),
            (os.getenv("DANDORI_INTERNAL_REPO", "example/DANDORI"), int(os.getenv("DANDORI_INTERNAL_ID", "0")), "internal"))
ARCHIVE = "DANDORI.xcarchive"
APP = "DANDORI.app"
OPTIONS = "ExportOptions.plist"
XCODE = "/usr/bin/xcodebuild"


def preflight(work, team):
    """The xcarchive itself leaves the Mac. Reject unexpected siblings and options."""
    archive = work / ARCHIVE
    options = work / OPTIONS
    require(not options.is_symlink() and plistlib.loads(options.read_bytes()) == {
        "method": "developer-id", "signingStyle": "automatic", "destination": "upload", "teamID": team
    }, "Unexpected Xcode export options.")
    for parent, names in ((archive, {"Products", "Info.plist"}),
                          (archive / "Products", {"Applications"}),
                          (archive / "Products/Applications", {APP})):
        require(not parent.is_symlink() and {p.name for p in parent.iterdir()} == names
                and all(not p.is_symlink() for p in parent.iterdir()), "Unexpected archive contents.")
    app = (archive / "Products/Applications" / APP).resolve(strict=True)
    info = release.metadata(app)
    data = (archive / "Info.plist").read_bytes()
    props = {k: info[k] for k in ("CFBundleIdentifier", "CFBundleVersion", "CFBundleShortVersionString")}
    props.update(Team=team, ApplicationPath="Applications/" + APP)
    meta = plistlib.loads(data)
    require(set(meta) == {"ArchiveVersion", "CreationDate", "ApplicationProperties", "Name", "SchemeName"}
            and meta["ApplicationProperties"] == props and meta["Name"] == meta["SchemeName"] == "DANDORI"
            and meta["ArchiveVersion"] == 2, "Wrong Apple team or archive metadata.")
    privacy = release.Privacy(release.local_markers())
    privacy.scan(data)
    privacy.bundle(app)
    release.run("/usr/bin/codesign", "--verify", "--deep", "--strict", app)
    return info


def prepare(work, team, sdk):
    require(not work.exists() and not work.is_symlink(), "Use a new folder. Retry export separately.")
    require(not release.check.tracked_files_are_generic(), "Source privacy checks failed.")
    sources = inputs()
    subprocess.run([sys.executable, "-B", package.HERE / "package.py", "--archive-team", team,
                    "--sparkle-archive", sdk.resolve(strict=True), "--output", work], check=True)
    info = preflight(work, team)
    require(sources == inputs(), "Source changed during build.")
    (work / "build.json").write_text(json.dumps(dict(sources=sources, team=team, key=info["SUPublicEDKey"])))


def upload(work, team):
    record = json.loads((work / "build.json").read_bytes())
    require(record["team"] == team and record["sources"] == inputs(), "Build inputs or Apple team changed.")
    info = preflight(work, team)
    require(record["key"] == info["SUPublicEDKey"], "Update key changed.")
    with (work / "submission-started").open("x") as marker:
        marker.write("Check Xcode Organizer before retrying. Never send a duplicate submission.\n")
    subprocess.run([XCODE, "-exportArchive", "-archivePath", work / ARCHIVE,
                    "-exportOptionsPlist", work / OPTIONS, "-exportPath", work / "submission",
                    "-allowProvisioningUpdates"], check=True)


def export(work, team):
    receipt = work / "build.json"
    require(not receipt.is_symlink(), "Indirect release record.")
    info = json.loads(receipt.read_bytes())
    require(info["team"] == team and info["sources"] == inputs(), "Build inputs or Apple team changed.")
    dest = work / "notarized"
    if not dest.exists():
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            export_dir = Path(tmp) / "notarized"
            subprocess.run([XCODE, "-exportNotarizedApp", "-archivePath", work / ARCHIVE,
                            "-exportPath", export_dir], check=True, stderr=subprocess.PIPE, text=True)
            export_dir.rename(dest)
    app = dest / APP
    require(not dest.is_symlink() and not app.is_symlink(), "Indirect Xcode export path.")
    final = release.metadata(app)
    require(final["SUPublicEDKey"] == info["key"], "Update key changed during export.")
    return app


def resume(work, team, sdk):
    """Build once. A reserved submission can only be exported, never submitted again."""
    if not work.exists():
        prepare(work, team, sdk)
    if not (work / "submission-started").exists() and not (work / "notarized").exists():
        upload(work, team)
    deadline = time.monotonic() + 1800
    delay = 15
    while True:
        try:
            app = export(work, team)
            break
        except subprocess.CalledProcessError as exc:
            if not (isinstance(exc.cmd, (tuple, list)) and "-exportNotarizedApp" in exc.cmd
                    and "is processing and not ready for distribution" in (exc.stderr or "")):
                raise
            if time.monotonic() + delay > deadline:
                raise TimeoutError("Still processing. Run resume with this same staging folder.") from exc
            print(f"Waiting for Apple. Checking the existing submission in {delay}s.", flush=True)
            time.sleep(delay)
            delay = min(120, delay * 2)
    release.verify_signed.verify(app, team)
    print(f"Verified {app}", flush=True)
    return app


def gh(*args):
    return subprocess.check_output(["gh", *args], stdin=subprocess.DEVNULL, timeout=180,
                                   env={**os.environ, "GH_HOST": "github.com", "GH_PROMPT_DISABLED": "1"})


def api(path):
    return json.loads(gh("api", "--hostname", "github.com", "repos/" + path))


def repository(channel):
    repo = channel[0]
    data = api(repo)
    require((data["full_name"], data["id"], data["visibility"]) == channel
            and data["permissions"]["push"] and not data["archived"], "Wrong repository or no write access.")
    return repo


def source_commit(repo, ref):
    """Never tag an unrelated default branch or upload the current working directory."""
    require(re.fullmatch(r"[0-9a-f]{40}", ref), "Use a full, reviewed release commit ID.")
    tree = api(f"{repo}/git/trees/{ref}?recursive=1")
    require(not tree["truncated"], "Incomplete GitHub source listing.")
    remote = {item["path"]: item["sha"] for item in tree["tree"] if item["type"] == "blob"}
    require(all(remote.get(k) == v for k, v in inputs().items()),
            "Remote source does not match the release checkout. No tag created.")
    return ref


def inputs():
    names = ["LICENSE", "desktop/tauri.conf.json", "desktop/build.rs", "desktop/vault/build.rs", "desktop/package.py", "desktop/sparkle.py"]
    for folder in ("desktop/ui", "desktop/icons"):
        names.extend(str(p.relative_to(package.ROOT)) for p in (package.ROOT / folder).iterdir()
                     if p.is_file() and p.name != "themes.css" and not p.name.startswith("."))
    for crate in ("desktop", "desktop/engine", "desktop/vault"):
        names.extend([crate + "/Cargo.toml", crate + "/Cargo.lock"])
        names.extend(str(p.relative_to(package.ROOT)) for p in (package.ROOT / crate / "src").rglob("*")
                      if p.is_file() and not p.name.startswith("."))
    names.extend(n for n in release.check.distribution_files(package.ROOT)
                  if n.startswith("core/") or n in {"packaging/desktop.py", "packaging/desktop.spec",
                      "packaging/build_desktop.py", "packaging/dock.icns", "packaging/dandori.png",
                      "packaging/icon-192.png", "packaging/icon-512.png"})
    import managed_payload
    names = sorted(set(names) | managed_payload.HELPERS)
    require(all(not (package.ROOT / n).is_symlink() and (package.ROOT / n).resolve(strict=True)
                == package.ROOT / n for n in names), "Indirect build input.")
    blobs = subprocess.check_output(["git", "hash-object", "--no-filters", "--", *names], cwd=package.ROOT,
                                    text=True).splitlines()
    require(len(names) == len(blobs), "Missing build input hashes.")
    return dict(zip(names, blobs))


def check_downloads(version, expected):
    # Confirm anonymous access through the exact Sparkle URLs before mirroring.
    # Corporate networks may require their HTTPS proxy for DNS as well.
    # Keep the download independent of GitHub credentials and curl config.
    env = {"PATH": "/usr/bin:/bin"}
    for key in ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"):
        if key in os.environ:
            env[key] = os.environ[key]
    for name, wanted in expected.items():
        url = sparkle.FEED if name == release.APPCAST else f"{release.RELEASES}/download/v{version}/{name}"
        for delay in (0, 2, 6, 15):
            time.sleep(delay)
            result = subprocess.run(["/usr/bin/curl", "-q", "--proto", "=https", "--proto-redir", "=https",
                                     "--max-redirs", "5", "--max-time", "90", "--max-filesize", "134217728",
                                     "--fail", "--silent", "--location", url], capture_output=True,
                                    env=env, stdin=subprocess.DEVNULL, timeout=100)
            if result.returncode == 0 and "sha256:" + hashlib.sha256(result.stdout).hexdigest() == wanted:
                break
        else:
            detail = f"curl exit {result.returncode}" if result.returncode else "digest mismatch"
            raise ValueError(f"Could not verify {name} ({detail}). Check the public release before retrying.")


def digest(path):
    require(path.is_file() and not path.is_symlink(), "Expected a regular release file.")
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def match(row, tag, commit, expected):
    assets = row["assets"]
    require(row["tag_name"] == tag and row["target_commitish"] == commit and not row["prerelease"]
            and len(assets) == len(expected)
            and {a["name"]: a.get("digest") for a in assets if a["state"] == "uploaded"} == expected,
            "Release target or uploaded bytes differ. No release will be overwritten.")


def verify_public(directory, commit):
    """Retry only the public checks with the original, already signed files."""
    version = settings.version()
    tag = "v" + version
    archive = directory / f"DANDORI-{version}-notarized.zip"
    feed = directory / release.APPCAST
    require(not directory.is_symlink(), "Expected the original assets directory.")
    expected = {p.name: digest(p) for p in (archive, feed)}
    repo = CHANNELS[0][0]
    source_commit(repo, commit)
    current = api(repo + "/releases/latest")
    match(current, tag, commit, expected)
    require(not current["draft"] and api(f"{repo}/commits/{tag}")["sha"] == commit,
            "Latest public release tag does not match the reviewed commit.")
    check_downloads(version, expected)
    print(f"Verified {tag} at {commit}. Both anonymous downloads match the signed files.")


def publish(repo, commit, assets, expected, version):
    tag = "v" + version
    require({p.name: digest(p) for p in assets} == expected, "Release staging changed.")
    # On a retry only resume a byte-identical draft or verify the published release.
    def lookup():
        rows = api(repo + "/releases?per_page=100")
        found = [r for r in rows if r["tag_name"] == tag]
        require(len(found) <= 1, "Ambiguous GitHub release.")
        return found[0] if found else None

    row = lookup()
    if row is None:
        require(not any(r["ref"] == "refs/tags/" + tag for r in api(repo + "/git/matching-refs/tags/" + tag)), "Tag already exists. Check it before publishing.")
        gh("release", "create", tag, *map(str, assets), "--repo", repo, "--target", commit, "--draft",
           "--title", "DANDORI " + version, "--notes",
           "Apple silicon · macOS 12 or later. Download the notarized ZIP. The XML file is for signed updates.")
        row = lookup()
    require(row is not None, "GitHub has not confirmed the draft.")
    match(row, tag, commit, expected)
    if row["draft"]:
        latest = api(repo + "/releases/latest")
        previous = re.fullmatch(r"v(\d+\.\d+\.\d+)(?:[-.].*)?", latest["tag_name"])
        require(previous and tuple(map(int, previous[1].split("."))) < tuple(map(int, version.split("."))),
                "Refusing to supersede an unknown, equal or newer release.")
        gh("release", "edit", tag, "--repo", repo, "--draft=false", "--latest")
    current = api(repo + "/releases/latest")
    match(current, tag, commit, expected)
    require(not current["draft"] and current["id"] == row["id"], "New release is not the latest.")
    require(api(f"{repo}/commits/{tag}")["sha"] == commit, "Unexpected release tag target.")
    print(f"Verified https://github.com/{repo}/releases/tag/{tag}", flush=True)


def ship(work, team, signer, refs, *, public_only=False):
    app = export(work, team)
    channels = CHANNELS[:1] if public_only else CHANNELS
    require(len(channels) == len(refs), "A verified commit is required for each repository.")
    targets = [(repository(channel), ref) for channel, ref in zip(channels, refs)]
    for repo, ref in targets:
        source_commit(repo, ref)
    publish_verified(work, team, signer, app, targets)


def release_targets(mirror=None):
    """Resolve and pin matching release branches before any Apple submission."""
    channels = [CHANNELS[0]]
    if mirror:
        name, identity = mirror
        require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", name)
                and all(part not in (".", "..") for part in name.split("/"))
                and identity.isdecimal() and int(identity) > 0, "Expected a private repository and numeric ID.")
        channels.append((name, int(identity), "private"))
    targets = []
    for channel in channels:
        repo = repository(channel)
        ref = api(repo + "/commits/main")["sha"]
        source_commit(repo, ref)
        targets.append((repo, ref))
    return targets


def deliver(work, team, sdk, signer, mirror=None, check_only=False):
    targets = release_targets(mirror)
    for repo, ref in targets:
        print(f"Matched {repo} at {ref}", flush=True)
    if check_only:
        return
    app = resume(work, team, sdk)
    # Verify again against the frozen bundle inputs in case the checkout changed
    # during notarization. Never resolve a moving branch a second time.
    for repo, ref in targets:
        source_commit(repo, ref)
    publish_verified(work, team, signer, app, targets)


def publish_verified(work, team, signer, app, targets):
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        assets = release.prepare(app, team, signer, Path(tmp) / "assets")
        version = settings.version()
        expected = {p.name: digest(p) for p in assets}
        require(len(assets) == 2 and set(expected) == {f"DANDORI-{version}-notarized.zip", release.APPCAST},
                "Unexpected release payload.")
        for repo, ref in targets:
            publish(repo, ref, assets, expected, version)
            if repo == CHANNELS[0][0]:
                try:
                    check_downloads(version, expected)
                except (ValueError, OSError, subprocess.TimeoutExpired):
                    # Preserve the exact signed bytes for a read-only retry.
                    stage = Path(tmp) / "assets"
                    if stage.is_dir():
                        retry = Path(tempfile.mkdtemp(prefix="recheck-", dir=work)) / "assets"
                        stage.rename(retry)
                        print(f"Retry verify-public with --assets {retry} --commit {ref}", flush=True)
                    raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path, help="Private staging folder outside the checkout")
    parser.add_argument("--team", required=True)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("prepare", "submit", "resume"):
        actions.add_parser(action).add_argument("--sparkle-archive", type=Path, required=True)
    deliver_cmd = actions.add_parser("deliver", help="Build, notarize, sign and publish using matching main branches")
    deliver_cmd.add_argument("--sparkle-archive", type=Path, required=True)
    deliver_cmd.add_argument("--sparkle-bin", type=Path, required=True)
    deliver_cmd.add_argument("--private-mirror", nargs=2, metavar=("OWNER/REPO", "ID"))
    deliver_cmd.add_argument("--check-only", action="store_true", help="Only verify release repositories and source files")
    actions.add_parser("upload")
    actions.add_parser("verify")
    cmd = actions.add_parser("publish")
    cmd.add_argument("--sparkle-bin", type=Path, required=True)
    cmd.add_argument("--commits", nargs=2, metavar=("PUBLIC", "INTERNAL"), required=True)
    verify = actions.add_parser("verify-public", help="Recheck published downloads without signing or uploading")
    verify.add_argument("--commit", required=True)
    verify.add_argument("--assets", required=True, type=Path)
    public = actions.add_parser("publish-public")
    public.add_argument("--sparkle-bin", type=Path, required=True)
    public.add_argument("--commit", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    os.environ.setdefault("DEVELOPER_DIR", "/Applications/Xcode.app/Contents/Developer")
    release.native_runtime._requirement(args.team)
    work = args.work.resolve()
    require(sys.platform == "darwin" and os.uname().machine == "arm64", "Release on an Apple silicon Mac.")
    require(not args.work.is_symlink() and not work.is_relative_to(package.ROOT),
            "Choose a private staging folder outside the source tree.")
    if args.action == "verify-public":
        return verify_public(args.assets, args.commit)
    if args.action == "deliver":
        return deliver(work, args.team, args.sparkle_archive, args.sparkle_bin, args.private_mirror, args.check_only)
    if args.action == "resume":
        return resume(work, args.team, args.sparkle_archive)
    if args.action in ("prepare", "submit"):
        prepare(work, args.team, args.sparkle_archive)
    if args.action in ("submit", "upload"):
        upload(work, args.team)
    elif args.action == "verify":
        release.verify_signed.verify(export(work, args.team), args.team)
    elif args.action == "publish-public":
        ship(work, args.team, args.sparkle_bin, [args.commit], public_only=True)
    elif args.action == "publish":
        ship(work, args.team, args.sparkle_bin, args.commits)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        if exc.stderr:
            print(exc.stderr, file=sys.stderr)
        raise
