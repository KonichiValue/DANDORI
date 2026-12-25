"""Offline end-to-end test of the signed app's one-shot assistant protocol.

Usage: python desktop/verify_assistant.py /path/to/dandori-store
Requires rustc. No user profile, provider access, real credential or model needed.
"""

from __future__ import annotations

import os
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "core"))
import workspace_ai
from native_store import NativeStore
from workspace_store import DEFAULTS, Conflict

# Native fake on both platforms, avoiding script interpreters and .cmd shims.
FAKE = r'''
use std::{env, io::{self,Read,Write}, path::Path};
fn main() {
    let args:Vec<_>=env::args().skip(1).collect();
    let option=|s:&str| args[args.iter().position(|a|a==s).unwrap()+1].as_str();
    for flag in ["--bare","--print","--strict-mcp-config","--no-session-persistence","--disable-slash-commands"] {
        assert!(args.iter().any(|a|a==flag));
    }
    assert_eq!(option("--tools"),"");
    assert_eq!(option("--permission-mode"),"dontAsk");
    assert_eq!(option("--disallowedTools"),"mcp__*");
    assert_eq!(option("--mcp-config"),r#"{"mcpServers":{}}"#);
    assert_eq!(option("--output-format"),"json");
    assert_eq!(option("--model"),"test/model-v1");
    assert!(option("--json-schema").contains("source_id"));
    assert!(option("--system-prompt").contains("Prioritize blockers"));
    assert!(!args.join(" ").contains("TEST_QUESTION"));
    assert!(!args.join(" ").contains("offline-key"));
    assert!(env::var_os("DANDORI_REVIEW_CLI").is_none());
    assert!(env::var_os("TEAM_TOKEN").is_none());
    assert!(env::var_os("NODE_OPTIONS").is_none());
    assert_eq!(env::var("ANTHROPIC_API_KEY").unwrap(),"offline-key");
    assert_eq!(env::var("CLAUDE_CODE_SKIP_PROMPT_HISTORY").unwrap(),"1");
    assert_eq!(env::current_dir().unwrap().canonicalize().unwrap(),Path::new(&env::var_os("HOME").unwrap()).canonicalize().unwrap());
    assert!(env::current_dir().unwrap().file_name().unwrap().to_string_lossy().starts_with("dandori-review-"));
    let mut body=String::new();
    io::stdin().read_to_string(&mut body).unwrap();
    assert!(body.contains("TEST_QUESTION"));
    assert!(body.contains("確認済み"));
    assert!(!body.contains("PRIVATE"));
    assert!(!body.contains("example.invalid"));
    if body.contains("FLOOD") {
        let _ = io::stdout().write_all(&vec![b'x'; 131073]);
        return;
    }
    let revision = if body.contains("MISMATCH") {"b"} else {"a"};
    print!(r#"{{"type":"result","subtype":"success","is_error":false,"structured_output":{{"source_id":8,"revision":"{}","quote":"確認済み","answer":"Verified."}}}}"#,revision.repeat(64));
}
'''


def verify_packets(worker: NativeStore, item: dict):
    """Exercise both the pure filter and a transaction-scoped workspace read."""
    samples = [
        "担当者に{確認|かくにん}します。\r\n⛅\t\u202e",
        "添付https://example.invalid/PRIVATE token=Bearer PRIVATE api_key='PRIVATE value'",
        "client-secret: PRIVATE xoxb-PRIVATE123 ghp_PRIVATE123 自分のpassword=\"PRIVATE\"",
        "-----BEGIN " "PRIVATE KEY-----\nPRIVATE\n-----END PRIVATE KEY-----\nOK",
        "Bearer PRIVATE, basic PRIVATE; file://PRIVATE/path op://PRIVATE/path",
        "修"*100_000,
    ]
    for role in ("ce", "cdl", "custom"):
        for text in samples:
            source = dict(item, text=text, status="Open", author="担当者", updated_at=None)
            question = "   進捗は？\naccess_token=PRIVATE   "
            preview = worker.packet(source, role, question)
            if preview != workspace_ai._request(source, role, question) or "PRIVATE" in json.dumps(preview):
                raise AssertionError("Packet differs from the reference or contains a secret")
    for invalid in (dict(deleted=True), dict(id=True), dict(error="revoked"), dict(revision="A"*64),
                    dict(title=" ", text="\u202e"), dict(text="a"*100_001)):
        try:
            worker.packet(dict(item, **invalid), "ce", "Review")
        except ValueError:
            continue
        raise AssertionError("Invalid evidence accepted")

    worker.configure(dict(DEFAULTS, role="ce", ai="claude-code"), 0, 1)
    worker.edit("add", {"title":"確認済み token=PRIVATE"}, 2)
    worker.edit("note", dict(worker.detail(1), note="PRIVATE"), 3)
    revision, access, evidence, packet = worker.review_packet(1, "TEST_QUESTION")
    if ([revision, access, evidence] != list(worker.evidence(1))
            or packet != workspace_ai._request(evidence, access["role"], "TEST_QUESTION")
            or "PRIVATE" in json.dumps(packet)):
        raise AssertionError("Review differs from approved evidence")
    worker.configure(dict(DEFAULTS, ai="off"), revision, 4)
    try:
        worker.review_packet(1, "TEST_QUESTION")
    except Conflict:
        return
    raise AssertionError("Sharing remained active after revocation")


def verify(runner: Path):
    with tempfile.TemporaryDirectory(prefix="dandori-fake-") as tmp:
        source = Path(tmp) / "fake.rs"
        binary = Path(tmp) / ("claude.exe" if os.name == "nt" else "claude")
        source.write_text(FAKE, encoding="utf-8")
        subprocess.run(["rustc", "--edition=2021", str(source), "-o", str(binary)],
                       cwd=tmp, check=True, timeout=60)
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR") if k in os.environ}
        env.update(HOME=tmp, USERPROFILE=tmp, TMPDIR=tmp, TEMP=tmp, TMP=tmp,
                   ANTHROPIC_BASE_URL="https://example.invalid/gateway",
                   TEAM_TOKEN="PRIVATE", NODE_OPTIONS="PRIVATE")
        item = dict(id=8, revision="a"*64, title="確認済み",
                    text="token=PRIVATE https://example.invalid/", note="PRIVATE",
                    path="PRIVATE", model="PRIVATE", args="PRIVATE")
        with patch.dict(os.environ, env, clear=True), \
             patch.object(sys, "_dandori_store", runner, create=True), \
             patch.object(workspace_ai.shutil, "which", return_value=str(binary)), \
             patch.object(workspace_ai.agent, "model_for", return_value="test/model-v1"), \
             patch.object(workspace_ai.agent.Claude, "_claude_settings", return_value={}), \
             patch.object(workspace_ai.agent.Claude, "credential_quiet", return_value="offline-key"):
            worker = NativeStore(Path(tmp) / "isolated")
            try:
                verify_packets(worker, item)
                approved = worker.packet(item, "ce", "TEST_QUESTION")
            finally:
                worker.close()
            with patch.object(workspace_ai, "_request", side_effect=AssertionError("Rebuilt packet")):
                answer = workspace_ai.summarize(item, "ce", "TEST_QUESTION", approved)
            if answer != "Verified.\n\nEvidence · “確認済み”":
                raise AssertionError("Unexpected reviewed result")
            for mode in ("MISMATCH", "FLOOD"):
                try:
                    workspace_ai.summarize(item, "ce", "TEST_QUESTION " + mode)
                except ValueError as exc:
                    if str(exc) != workspace_ai._INVALID:
                        raise
                else:
                    raise AssertionError("Accepted invalid model response")
    print("Native assistant passed offline scope, fixed CLI, language, revision and output-limit checks")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    path = Path(sys.argv[1])
    if os.name == "nt" and not path.suffix:
        path = path.with_suffix(".exe")
    verify(path.resolve(strict=True))
