"""Exercise a synthetic brief. Only an explicit --open launches a desktop assistant."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import stat
import sys
import tempfile
import time

TARGETS = ("grok-build", "claude-desktop", "claude-code", "codex")


def require(value, message):
    if not value:
        raise RuntimeError(message)


def verify(root, target, timeout):
    # This is a standalone process. Resolve all storage before importing adapters.
    os.environ.pop("DANDORI_CLIENT", None)
    sys._dandori_home = root
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
    import settings
    settings.REPO = root
    import serve_ai
    import workspace_app

    require(settings.agent_directory() == root and settings.CLIENT_DIR == root / "clients/default",
            "Expected an isolated workspace")
    settings.STATE_DIR.mkdir(parents=True)
    board = settings.STATE_DIR / "board.json"
    ticket = {"ref": "SAMPLE", "id": "123", "title_en": "Sample handoff",
              "items": [{"id": 1, "title": "Verify the selected brief"}]}
    other = {"ref": "OTHER", "id": "124", "title_en": "Excluded sample"}
    board.write_text(json.dumps({"tickets": [ticket, other]}), encoding="utf-8")
    try:
        request = dict(ref="ticket:SAMPLE", deliveryRevision=workspace_app.delivery_revision(),
                       mode="default", target="copy-brief")
        for name in serve_ai.PORTABLE:
            code, reply = serve_ai.open_in_ai(dict(request, target=name))
            require(code == 200 and reply["portable"] and not reply["opened"]
                    and "Sample handoff" in reply["brief"] and "Excluded sample" not in reply["brief"],
                    "Incorrect portable scope")
        code, _ = serve_ai.open_in_ai(dict(request, action="check-brief", deliveryRevision="old"))
        require(code == 409, "Stale clipboard preview accepted")
        for name in TARGETS:
            code, _ = serve_ai.open_in_ai(dict(request, target=name))
            require(code == 400, "Unreviewed launch accepted")
        print("Portable previews, ticket scope, stale check and review requirements passed.", flush=True)
        if not target:
            return
        proof = secrets.token_hex(12)
        receipt = root / "received.txt"
        reviewed = ("DANDORI synthetic test. No customer data. Only write the following code "
                    f"as plain text to {receipt} in this test folder, then stop. "
                    f"Do not read other files, access services or send messages. Code: {proof}")
        code, result = serve_ai.open_in_ai(dict(request, target=target, reviewed=reviewed))
        require(code == 200, "Could not prepare test handoff")
        path = root / result["context_file"]
        require(path.parent == settings.TMP_DIR and not path.is_symlink()
                and path.read_text(encoding="utf-8") == reviewed
                and stat.S_IMODE(path.stat().st_mode) == 0o600
                and proof not in result["instructions"], "Unsafe or altered handoff")
        require(result["opened"] and not result.get("fallback_copy"),
                f"{target} needs the manual paste fallback. Delivery unverified.")
        print(f"{target} opened. Waiting for a receipt in {root}", flush=True)
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            if (not receipt.is_symlink() and receipt.is_file() and receipt.stat().st_size < 128
                    and receipt.read_bytes().strip() == proof.encode()):
                print(f"{target} returned the unique code from the reviewed file.")
                return
            time.sleep(1)
        raise RuntimeError("No receipt. Opening the app alone does not verify delivery.")
    finally:
        workspace_app.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--open", choices=TARGETS, help="Start one live test. May use paid model quota.")
    parser.add_argument("--timeout", type=int, default=150)
    args = parser.parse_args()
    if args.open and sys.platform != "darwin":
        parser.error("Desktop launch verification requires macOS")
    with tempfile.TemporaryDirectory(prefix="DANDORI-brief-") as temp:
        verify(Path(temp).resolve(), args.open, args.timeout)
