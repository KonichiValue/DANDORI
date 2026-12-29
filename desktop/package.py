"""Build and test a native package or a local Xcode archive. Never uploads or installs."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
# Increase for each distributed Mac build, including prerelease -> final.
# A semantic release number alone can go backwards at that transition.
MAC_BUILD = "20"


def smoke(engine, *, quit_from_settings=False):
    """Exercise a separate, disposable workspace through the actual engine executable."""
    with subprocess.Popen([str(engine), "--native-fixture"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
        guard = threading.Timer(45, child.kill)
        guard.start()
        try:
            ready = child.stdout.readline(100)
            match = re.fullmatch(rb"DANDORI/1 fixture ([0-9]+)\r?\n", ready)
            if not match:
                raise RuntimeError("The engine did not announce the test workspace.")
            port = int(match[1])
            def request(path, body=None, status=200, headers=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
                try:
                    conn.request("GET" if body is None else "POST", path,
                                 None if body is None else json.dumps(body), headers or {})
                    reply = conn.getresponse()
                    raw = reply.read()
                    if reply.status != status:
                        raise RuntimeError(f"{path} returned {reply.status}")
                    return raw if body is None else json.loads(raw)
                finally:
                    conn.close()

            page = request("/workspace")
            key = re.search(rb'name="desk-key" content="([^"]+)"', page)[1].decode()
            auth = {"X-Desk-Key": key, "Content-Type": "application/json"}
            def api(action, status=200, **kwargs):
                return request("/api/workspace", dict(kwargs, action=action), status, auth)
            request("/api/workspace", {"action":"state"},403)
            request("/api/workspace", {"action":"state"},403, dict(auth, Origin="https://example.org"))
            initial = api("state")
            assert initial["storage"] == "rust"
            assert initial["desktop"] and len(initial["items"]) == 1 and not initial["sources"]
            assert api("state", after=initial["seq"])["same"]
            api("add", title="Review 進捗")
            update = api("state", after=initial["seq"])
            assert len(update["items"]) == 1 and not update["reset"]
            row = update["items"][0]
            ref = {k:row[k] for k in ("id","edit","revision")}
            api("note", note="保存", **ref)
            api("note", 409, note="stale", **ref)
            item = api("detail", id=row["id"])
            assert item["note"] == "保存"
            api("done", **{**ref, "edit": item["edit"]})
            assert api("state")["items"][0]["done"]
            api("prefs", prefs=dict(initial["prefs"], theme="christmas", role="ce"), rev=initial["rev"])
            assert api("state")["prefs"]["theme"] == "christmas"
            assert request("/icon-192.png") == (ROOT/"packaging/icon-192.png").read_bytes()
            assert request("/icon-512.png") == (ROOT/"packaging/icon-512.png").read_bytes()
            assert len(request("/workspace.js")) > 10000 and len(request("/workspace.css")) > 2000
            assert b'id="split"' in page and b'DandoriTicket' in request("/ticket.js")
            assert len(request("/ticket.css")) > 500
            assert b"data-theme=yoru" in request("/workspace-themes.css")
            for theme in ("kraken","sakura","christmas","ukiyoe"):
                art = request("/workspace-art/" + theme + ".css")
                assert b"data:image/" in art and b"@font-face" not in art and b'url("https:' not in art
            request("/workspace-art/other.css", status=404)
            if quit_from_settings:
                request("/api/desktop/quit", {}, 202, auth)
            else:
                child.stdin.close()
            if child.wait(timeout=8)!=0:
                raise RuntimeError("The test workspace did not close cleanly.")
        finally:
            guard.cancel()
            if child.poll() is None:
                child.kill()
    print("Native engine passed local edits, conflicts, origin checks, role, theme, delta and exit")


def verify_engine(exe):
    from check_owner import check
    smoke(exe)
    smoke(exe, quit_from_settings=True)
    check(exe)
    if sys.platform == "darwin":
        subprocess.run([sys.executable, "-B", "-E", "-s", str(HERE / "verify_managed.py"), str(exe)],
                       timeout=60, check=True)


def assemble(binary, engine, dest, fixture, *, archive_team=None, sparkle_archive=None, public_key=None):
    if sparkle_archive and not archive_team:
        raise ValueError("An update channel requires the native Mac release identifier.")
    if archive_team and not sparkle_archive:
        raise ValueError("Provide the verified Sparkle archive before building a release.")
    if archive_team is not None and (fixture or sys.platform != "darwin"
                                     or not re.fullmatch("[0-9A-Z]{10}", archive_team)):
        raise ValueError("An archive requires a Mac build and Apple team ID.")
    if dest.exists():
        raise ValueError("Choose a fresh staging directory.")
    dest.mkdir(parents=True)
    mac = sys.platform == "darwin"
    name = "DANDORI Test" if fixture else "DANDORI Preview"
    if mac:
        if archive_team:
            name = "DANDORI"
            archive = dest / "DANDORI.xcarchive"
            app = archive / "Products/Applications/DANDORI.app"
        else:
            app = dest / (name + ".app")
        contents = app/"Contents"
        for folder in ("MacOS", "Resources", "Helpers"):
            (contents/folder).mkdir(parents=True, exist_ok=True)
        engine_bundle = contents/"Helpers/DANDORI Engine.app"
        shutil.copytree(engine, engine_bundle, symlinks=True)
        exe = engine_bundle/"Contents/MacOS/DANDORI"
        shutil.copy2(binary, contents/"MacOS/DANDORI")
        shutil.copyfile(ROOT/"LICENSE", contents/"Resources/LICENSE")
        icon = engine_bundle/"Contents/Resources/DANDORI.icns"
        if not icon.is_file() or icon.read_bytes() != (ROOT/"packaging/dock.icns").read_bytes():
            raise ValueError("Missing or outdated macOS Dock icon")
        shutil.copyfile(icon, contents/"Resources/icon.icns")
        version = json.loads((HERE / "tauri.conf.json").read_text())["version"]
        match = re.fullmatch(r"(\d+\.\d+\.\d+)(?:-(?:alpha|beta|rc)\.(\d+))?", version)
        if not match:
            raise ValueError("Expected a numeric release version or a numbered prerelease.")
        info = dict(CFBundleName=name, CFBundleDisplayName=name, CFBundleExecutable="DANDORI",
                    CFBundleIdentifier="app.dandori.test" if fixture else "app.dandori.native.preview",
                    CFBundleIconFile="icon.icns", CFBundlePackageType="APPL",
                    CFBundleShortVersionString=match[1], CFBundleVersion=MAC_BUILD,
                    NSHighResolutionCapable=True, NSAppTransportSecurity=dict(NSAllowsLocalNetworking=True))
        if archive_team:
            import sparkle, managed_payload
            managed_payload.embed(ROOT, app)
            info.update(sparkle.embed(contents, sparkle_archive, public_key))
            if public_key is not None:
                info["DandoriLocalTest"] = True
            info.update(LSMinimumSystemVersion="12.0", CFBundleIdentifier="app.dandori.native", DandoriProtocol=1, DandoriEngineBuild=version)
            helper_info = engine_bundle / "Contents/Info.plist"
            helper = plistlib.loads(helper_info.read_bytes())
            helper.update(CFBundleIdentifier="app.dandori.native.engine", DandoriEngineBuild=version,
                          CFBundleName="DANDORI Engine", CFBundleDisplayName="DANDORI Engine",
                          CFBundleVersion=info["CFBundleVersion"])
            helper_info.write_bytes(plistlib.dumps(helper))
        (contents/"Info.plist").write_bytes(plistlib.dumps(info))
    else:
        app = dest/name
        shutil.copytree(engine,app/"engine")
        exe = app/"engine/DANDORI.exe"
        shutil.copy2(binary,app/"DANDORI.exe")
    store = binary.with_name("dandori-store.exe" if os.name=="nt" else "dandori-store")
    if store.is_symlink() or not store.is_file():
        raise ValueError("Build the Rust storage service before assembling the app.")
    installed = exe.with_name(store.name)
    shutil.copy2(store, installed)
    vault = binary.with_name("libdandori_vault.dylib" if mac else "dandori_vault.dll")
    if vault.is_symlink() or not vault.is_file():
        raise ValueError("Build the Rust credential service before assembling the app.")
    library = (exe.parents[1] / "Frameworks" if mac else exe.parent) / vault.name
    if (library.exists() or library.is_symlink()
            or library.parent.resolve(strict=True) != app.resolve() / library.parent.relative_to(app)):
        raise ValueError("Unexpected native credential library destination.")
    shutil.copy2(vault, library)
    if mac:
        for nested in (installed, library, engine_bundle, app):
            flags = ["--options", "runtime"] if archive_team and nested in (installed, library) else []
            subprocess.run(["codesign", "--force", "--sign", "-", *flags, str(nested)], check=True)
        subprocess.run(["codesign","--verify","--strict","--deep",str(app)],check=True)
    if mac:
        sys.path.insert(0, str(ROOT / "core"))
        import native_runtime
        native_runtime.verify_description(installed, version)
    if archive_team:
        # Exercise the shipped verifier with only the resources future updates
        # will have. Never write bytecode inside the sealed app.
        subprocess.run([sys.executable, "-B", "-E", "-s", "-c",
                        "import package, sys; from pathlib import Path; package.verify_engine(Path(sys.argv[1]))",
                        str(exe.resolve())], cwd=app / managed_payload.FOLDER / "desktop", check=True, timeout=240)
        subprocess.run(["codesign", "--verify", "--strict", "--deep", str(app)], check=True)
    else:
        verify_engine(exe)
    if archive_team and public_key is None:
        # Ad hoc signatures have no shared Developer ID. Test with the normal
        # development signature, then harden the archive for Xcode signing.
        # Re-run verify_signed.py after export under real library validation.
        for nested in (engine_bundle, app):
            subprocess.run(["codesign", "--force", "--sign", "-", "--options", "runtime",
                            str(nested)], check=True)
        subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], check=True)
        # Only locally tested artifacts become Organizer archives. Keep cloud
        # signing and submission separate from every build/test invocation.
        props = {key: info[key] for key in
                 ("CFBundleIdentifier", "CFBundleVersion", "CFBundleShortVersionString")}
        props.update(ApplicationPath="Applications/DANDORI.app", Team=archive_team)
        (archive / "Info.plist").write_bytes(plistlib.dumps(dict(
            ArchiveVersion=2, CreationDate=datetime.now(timezone.utc).replace(tzinfo=None),
            Name="DANDORI", SchemeName="DANDORI", ApplicationProperties=props)))
        (dest / "ExportOptions.plist").write_bytes(plistlib.dumps(dict(
            method="developer-id", signingStyle="automatic", destination="upload", teamID=archive_team)))
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--fixture",action="store_true",help="Open a private test workspace with scheduling off")
    parser.add_argument("--archive-team", help="Prepare a local Mac archive, without submitting it")
    parser.add_argument("--sparkle-archive",type=Path,help="Approved Sparkle release tar.xz")
    args=parser.parse_args()
    if args.archive_team:
        # Rust embeds source locations in panic paths, including Cargo's cache.
        # Remap at compile time and keep the final private-path scan mandatory.
        remaps = [f"--remap-path-prefix={p}=/dandori/{label}" for p,label in
                  ((Path.home(),"home"), (ROOT,"source"))]
        previous = os.environ.get("CARGO_ENCODED_RUSTFLAGS")
        if previous is None:
            previous = "\x1f".join(os.environ.get("RUSTFLAGS", "").split())
        os.environ["CARGO_ENCODED_RUSTFLAGS"] = "\x1f".join(([previous] if previous else []) + remaps)
    target=Path(os.environ.get("CARGO_TARGET_DIR", HERE/"target")).resolve()
    build=["cargo","build","--locked","--target-dir",str(target)]
    store_build=build.copy()
    if not args.fixture:
        store_build.append("--release")
    subprocess.run(store_build,cwd=HERE/"engine",check=True)
    subprocess.run(store_build,cwd=HERE/"vault",check=True)
    if args.fixture:
        build.extend(["--features", "fixture"])
    else:
        build.append("--release")
    subprocess.run(build,cwd=HERE,check=True)
    binary=target/("debug" if args.fixture else "release")/("dandori-native.exe" if os.name=="nt" else "dandori-native")
    with tempfile.TemporaryDirectory(prefix="dandori-build-") as tmp:
        payload=Path(tmp)/"engine"
        subprocess.run([sys.executable,str(ROOT/"packaging/build_desktop.py"),"--output",str(payload),
                        "--http-smoke"],check=True)
        engine=payload/("DANDORI Preview.app" if sys.platform=="darwin" else "DANDORI")
        print(assemble(binary,engine,args.output.resolve(),args.fixture,archive_team=args.archive_team,sparkle_archive=args.sparkle_archive))


if __name__=="__main__":
    main()
