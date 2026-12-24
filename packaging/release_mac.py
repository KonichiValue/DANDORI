"""Make a signed DANDORI ZIP with the maintainer's own Xcode team."""
import argparse
import datetime
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def run(*args):
    subprocess.run(args, check=True, cwd=ROOT)


def submit(folder, team, identifier):
    if not re.fullmatch(r"[A-Z0-9]{10}", team) or not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", identifier):
        raise ValueError("Supply your Apple team ID and reverse-domain app identifier")
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT):
        raise ValueError("Use a clean checkout")
    folder.mkdir(mode=0o700)
    archive = folder / "DANDORI.xcarchive"
    app = archive / "Products/Applications/DANDORI.app"
    app.parent.mkdir(parents=True)
    run(ROOT / "packaging/package_mac.sh", "--app-only")
    run("ditto", ROOT / "dist/DANDORI.app", app)
    info = app / "Contents/Info.plist"
    metadata = plistlib.loads(info.read_bytes())
    version = (app / "Contents/Resources/runtime/core/.bundle-version").read_text().strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Invalid application version")
    props = dict(CFBundleIdentifier=identifier, CFBundleVersion=metadata["CFBundleVersion"], CFBundleShortVersionString=version)
    metadata.update(props)
    info.write_bytes(plistlib.dumps(metadata))
    run("codesign", "--force", "--options", "runtime", "--sign", "-", app)
    run("codesign", "--verify", "--strict", "--deep", app)
    props.update(Team=team, ApplicationPath="Applications/DANDORI.app")
    (archive / "Info.plist").write_bytes(plistlib.dumps(dict(
        Name="DANDORI", SchemeName="DANDORI", ArchiveVersion=2,
        CreationDate=datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
        ApplicationProperties=props)))
    options = folder / "options.plist"
    options.write_bytes(plistlib.dumps(dict(teamID=team, method="developer-id",
                                             destination="upload", signingStyle="automatic")))
    run("xcodebuild", "-exportArchive", "-archivePath", archive, "-exportOptionsPlist",
        options, "-exportPath", folder / "upload", "-allowProvisioningUpdates")


def export(folder):
    archive = folder / "DANDORI.xcarchive"
    props = plistlib.loads((archive / "Info.plist").read_bytes())["ApplicationProperties"]
    version = props["CFBundleShortVersionString"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Invalid archive version")
    destination = folder / f"DANDORI-{version}-notarized.zip"
    with tempfile.TemporaryDirectory(dir=folder) as scratch:
        tmp = Path(scratch)
        run("xcodebuild", "-exportNotarizedApp", "-archivePath", archive, "-exportPath", tmp / "out")
        run("ditto", "-c", "-k", "--keepParent", tmp / "out/DANDORI.app", tmp / "app.zip")
        run("ditto", "-x", "-k", tmp / "app.zip", tmp / "verify")
        app = tmp / "verify/DANDORI.app"
        run("codesign", "--verify", "--strict", "--deep", app)
        signature = subprocess.run(["codesign", "-dvv", app], capture_output=True,
                                   check=True, text=True).stderr.splitlines()
        if not (f"TeamIdentifier={props['Team']}" in signature and
                f"Identifier={props['CFBundleIdentifier']}" in signature and
                any(s.startswith("Authority=Developer ID Application:") for s in signature) and
                any("(runtime)" in s for s in signature)):
            raise ValueError("Check the app identifier, Developer ID, team and hardened runtime")
        run("xcrun", "stapler", "validate", app)
        run("spctl", "--assess", "--type", "execute", app)
        if shutil.which("syspolicy_check"):
            run("syspolicy_check", "distribution", app)
        os.link(tmp / "app.zip", destination)
    print(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(required=True)
    stage = actions.add_parser("submit")
    stage.add_argument("folder", type=Path)
    stage.add_argument("team")
    stage.add_argument("identifier")
    stage.set_defaults(action=submit)
    finish = actions.add_parser("export")
    finish.add_argument("folder", type=Path)
    finish.set_defaults(action=export)
    args = vars(parser.parse_args())
    args["folder"] = args["folder"].resolve()
    action = args.pop("action")
    action(**args)
