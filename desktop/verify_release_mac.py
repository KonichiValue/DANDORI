"""Offline Xcode and two-repository release tests. No network or real credentials."""
import copy
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import patch

import release_mac as mac


class Promotion(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.team = "ABCDEFGHIJ"
        self.versions = ("1" * 40, "2" * 40)
        self.repos = [row[0] for row in mac.CHANNELS]
        self.version = mac.settings.version()
        self.files = (self.work / f"DANDORI-{self.version}-notarized.zip", self.work / mac.release.APPCAST)
        for path in self.files:
            path.write_bytes(path.name.encode())
        self.assets = [dict(name=p.name, state="uploaded", digest=mac.digest(p)) for p in self.files]
        self.calls, self.rows = [], {}
        self.enterContext(patch.object(mac, "api", self.api))
        self.enterContext(patch.object(mac, "gh", self.gh))
        self.enterContext(patch.object(mac, "export", return_value=self.work / mac.APP))
        self.enterContext(patch.object(mac, "source_commit"))
        self.download = self.enterContext(patch.object(mac, "check_downloads"))
        self.prepare = self.enterContext(patch.object(mac.release, "prepare", return_value=self.files))

    def api(self, path):
        repo = "/".join(path.split("/")[:2])
        i = self.repos.index(repo)
        _, identity, visibility = mac.CHANNELS[i]
        if repo == path:
            return dict(full_name=repo, id=identity, visibility=visibility,
                        permissions={"push": True}, archived=False)
        if path.endswith("/releases?per_page=100"):
            return [copy.deepcopy(self.rows[repo])] if repo in self.rows else []
        if "/git/matching-refs/tags/" in path:
            return []
        if path.endswith("/releases/latest"):
            row = self.rows[repo]
            return {"tag_name": "v1.3.4"} if row["draft"] else copy.deepcopy(row)
        if path.endswith("/commits/v" + self.version):
            return {"sha": self.versions[i]}
        raise AssertionError(path)

    def gh(self, *args):
        self.assertEqual(args[0], "release")
        repo = args[args.index("--repo") + 1]
        self.calls.append((repo, args[1]))
        if args[1] == "create":
            self.assertIn("--draft", args)
            self.assertEqual(args[3:5], tuple(map(str, self.files)))
            self.rows[repo] = dict(id=len(self.calls), tag_name=args[2], prerelease=False,
                                   target_commitish=args[args.index("--target") + 1],
                                   draft=True, assets=copy.deepcopy(self.assets))
        else:
            self.assertEqual(args[1], "edit")
            self.assertIn("--draft=false", args)
            self.rows[repo]["draft"] = False

    def ship(self):
        with patch("builtins.print"):
            mac.ship(self.work, self.team, self.work, self.versions)

    def test_public_only_never_touches_a_mirror(self):
        with patch("builtins.print"):
            mac.ship(self.work, self.team, self.work, self.versions[:1], public_only=True)
        self.assertEqual(list(self.rows), [mac.CHANNELS[0][0]])

    def test_resume_waits_without_resubmitting(self):
        (self.work / "submission-started").touch()
        app = self.work / mac.APP
        pending = mac.subprocess.CalledProcessError(70, [mac.XCODE, "-exportNotarizedApp"],
                    stderr='Archive is processing and not ready for distribution.')
        with patch.object(mac, "export", side_effect=[pending, pending, app]), \
                patch.object(mac.time, "sleep") as sleep, patch.object(mac, "upload") as upload, \
                patch.object(mac.release.verify_signed, "verify") as verify:
            mac.resume(self.work, self.team, None)
            self.assertEqual(sleep.call_count, 2)
            verify.assert_called_once_with(app, self.team)
            upload.assert_not_called()

    def test_resume_stops_on_real_error(self):
        (self.work / "submission-started").touch()
        denied = mac.subprocess.CalledProcessError(70, [mac.XCODE, "-exportNotarizedApp"], stderr="Denied")
        with patch.object(mac, "export", side_effect=denied), patch.object(mac.time, "sleep") as sleep, \
                self.assertRaises(mac.subprocess.CalledProcessError):
            mac.resume(self.work, self.team, None)
        sleep.assert_not_called()

    def test_order_and_repeat(self):
        self.ship()
        self.ship()
        self.assertEqual(self.calls, [(repo, action) for repo in self.repos for action in ("create", "edit")])

    def test_resume_internal(self):
        self.ship()
        self.rows[self.repos[1]]["draft"] = True
        self.calls.clear()
        self.ship()
        self.assertEqual(self.calls, [(self.repos[1], "edit")])

    def test_changed_upload_or_extra_file(self):
        for change in ("digest", "extra", "missing"):
            self.calls.clear()
            self.rows.clear()
            self.assets = [dict(name=p.name, state="uploaded", digest=mac.digest(p)) for p in self.files]
            if change == "digest":
                self.assets[0]["digest"] = "sha256:wrong"
            elif change == "extra":
                self.assets.append(self.assets[1])
            else:
                self.assets.pop()
            with self.assertRaises(ValueError):
                self.ship()
            self.assertEqual(self.calls, [(self.repos[0], "create")])

    def test_wrong_repository_or_visibility(self):
        for key in ("id", "visibility", "full_name", "permissions", "archived"):
            def changed(path):
                result = self.api(path)
                if path == self.repos[1]:
                    result[key] = {"push": False} if key == "permissions" else "unexpected"
                return result
            with patch.object(mac, "api", changed), self.assertRaises(ValueError):
                self.ship()
            self.assertFalse(self.calls)

    def test_no_mirror_if_public_download_fails(self):
        self.download.side_effect = ValueError("Stale CDN")
        with self.assertRaises(ValueError):
            self.ship()
        self.assertEqual(self.calls, [(self.repos[0], "create"), (self.repos[0], "edit")])

    def test_no_unverified_uploads(self):
        self.prepare.side_effect = ValueError("Invalid Apple signature")
        with self.assertRaises(ValueError):
            self.ship()
        self.assertFalse(self.calls)

    def test_no_upload_with_source_mismatch(self):
        with patch.object(mac, "source_commit", side_effect=ValueError), self.assertRaises(ValueError):
            self.ship()
        self.assertFalse(self.calls)

    def test_newer_release(self):
        with patch.object(mac, "api", lambda p: {"tag_name": "v3.0.0"}
                          if p.endswith("/latest") else self.api(p)), self.assertRaises(ValueError):
            self.ship()
        self.assertEqual(self.calls, [(self.repos[0], "create")])

    def test_do_not_submit_twice(self):
        with patch.object(mac.subprocess, "run") as runner, self.assertRaises(ValueError):
            mac.prepare(self.work, self.team, self.work)
        runner.assert_not_called()

    def test_no_extra_files_in_xcode_archive(self):
        (self.work / mac.OPTIONS).write_bytes(plistlib.dumps(dict(
            method="developer-id", signingStyle="automatic", destination="upload", teamID=self.team)))
        folder = self.work / mac.ARCHIVE
        (folder / "Products/Applications/DANDORI.app").mkdir(parents=True)
        (folder / "Info.plist").write_bytes(b"")
        (folder / "notes.txt").write_bytes(b"private")
        with self.assertRaisesRegex(ValueError, "archive contents"):
            mac.preflight(self.work, self.team)

    def test_team_mismatch(self):
        (self.work / mac.OPTIONS).write_bytes(plistlib.dumps(dict(
            method="developer-id", signingStyle="automatic", destination="upload", teamID="OTHERTEAM1")))
        with self.assertRaisesRegex(ValueError, "export options"):
            mac.preflight(self.work, self.team)


if __name__ == "__main__":
    unittest.main()
