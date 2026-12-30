"""Offline workspace invariants. All records and grants are synthetic."""
import concurrent.futures
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))
import connectors
import settings
import workspace_app as app
from workspace_store import Conflict, DEFAULTS, Store, digest


def result(title="New task", cursor="next", identifier="1"):
    row = {"id": identifier, "title": title, "text": "Review public documentation."}
    row["revision"] = digest(row)
    return {"items": [row], "complete": True, "cursor": cursor}


SERVER = {"id": "team", "endpoint": "https://example.org/mcp"}
CFG = dict(SERVER, capabilities={"work": {"tool": "list_tasks", "schema_hash": "1"*64,
            "items": "items", "fields": {"id":"id","title":"title"}}})


class Workspace(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        # Path.home reads USERPROFILE on Windows. Keep both platforms inside
        # the disposable profile even when a test imports an adapter lazily.
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
        env.update(HOME=str(self.home), USERPROFILE=str(self.home))
        for obj in [patch.multiple(settings, STATE_DIR=self.home/"state", CLIENT_DIR=self.home,
                                   CONFIG=self.home/"config.json"), patch.dict(os.environ, env, clear=True)]:
            obj.start()
            self.addCleanup(obj.stop)
        self.s = app.store()
        self.s.configure(dict(DEFAULTS, role="ce"), 0, 0)

    def source(self):
        self.s.connect(CFG, "work", "Work", result(), None, 0)
        return self.s.snapshot()["sources"][0]

    def test_automatic_batch_never_duplicates_a_running_check(self):
        self.source()
        with self.assertRaises(ValueError):
            self.s.schedule(299, 4)
        self.assertEqual(self.s.schedule(299, 3), ([], 300))
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            attempts = list(pool.map(lambda _: self.s.schedule(300, 3), range(3)))
        jobs = [job for batch, _ in attempts for job in batch]
        self.assertEqual(len(jobs), 1)
        self.assertTrue(all(due == 480 for _, due in attempts))
        self.assertIsNone(self.s.claim(301, "team.work"))
        self.s.finish(jobs[0], 320, result())
        self.assertEqual(self.s.schedule(321, 2), ([], 620))
        self.s.configure(dict(DEFAULTS, interval=0), 1, 330)
        self.assertEqual(self.s.schedule(999, 3), ([], None))

    def test_live_review_models_and_read_only_ask(self):
        import quick_edit as edit
        config = self.home/".claude"/"settings.json"
        config.parent.mkdir(exist_ok=True)
        def write(alias):
            config.write_text(json.dumps({"env":{"ANTHROPIC_DEFAULT_SONNET_MODEL":alias,
                "SOME_KEY":"hidden"}, "availableModels":["future-1","--tools",None]}))
        write("managed-a")
        self.assertEqual(edit.review_models()["sonnet"],"managed-a")
        write("managed-next")
        choices = edit.model_choices()
        self.assertEqual(choices[0]["key"],"auto")
        self.assertIn("managed-next",str(choices))
        self.assertIn("future-1",str(choices))
        self.assertNotIn("hidden",str(choices))
        self.assertNotIn("--tools",str(choices))
        request = dict(workspace=True,kind="job",ref="item:7",instruction="Check status",deliveryRevision="guard")
        self.assertEqual(edit._run(dict(request,tier="--tools"))[0],400)
        data = json.loads((ROOT/"core/setup/sample-board.json").read_bytes())
        with patch.object(app,"delivery_revision",return_value="guard"), patch.object(edit.B,"load",return_value=data), \
                patch.object(edit,"_validate_candidate",side_effect=AssertionError), \
                patch.object(edit,"_auto_evidence_blocks",return_value=[]), patch.object(edit,"_apply_tick") as tick, \
                patch.object(edit,"_ask_json",return_value=({"action":"answer","tick":{"done":True}},None)) as model:
            self.assertEqual(edit._run(request)[0],409)
            self.assertEqual(model.call_args.args[2],"auto")
            self.assertTrue(model.call_args.kwargs["preview_only"])
            self.assertEqual(edit._run(dict(request,tier="sonnet"))[0],409)
            self.assertEqual(model.call_args.args[2],"managed-next")
            tick.assert_not_called()

    def test_copy_checks_revision_without_export(self):
        import serve_ai
        request = dict(action="check-brief",ref="ticket:Books",deliveryRevision="one",target="copy-brief")
        with patch.object(app,"delivery_revision",return_value="one"), \
             patch.object(serve_ai.mcp_server.B,"load",side_effect=AssertionError), \
             patch.object(serve_ai,"_launch",side_effect=AssertionError):
            self.assertEqual(serve_ai.open_in_ai(request),(200,{"current":True}))
            self.assertEqual(serve_ai.open_in_ai(dict(request,deliveryRevision="other"))[0],409)
            self.assertEqual(serve_ai.open_in_ai(dict(request,target="codex"))[0],400)
            self.assertEqual(serve_ai.open_in_ai(dict(request,target="cursor",action="handoff"))[0],400)

    def test_local_draft_guards_and_undo(self):
        import quick_edit as edit
        import board
        target = settings.STATE_DIR / "board.json"
        target.parent.mkdir(exist_ok=True)
        def write(message, sent=False):
            d = dict(body_en=message, body_ruby="{本|ほん}", sent=sent)
            job = dict(id=12, state="todo", draft=d)
            target.write_text(json.dumps(dict(next_id=13,tickets=[dict(id="17",ref="Books", items=[job])])), encoding="utf-8")
        def read():
            return board.by_id(board.load(), 12)[1]["draft"]["body_en"]
        body = dict(manual=True, kind="draft", ref="item:12", draft=1, text=dict(en="New"),
                    deliveryRevision="guard")
        with patch.multiple(board, BOARD=target, LOCKFILE=target.with_suffix(".lock")), \
                patch.object(app, "delivery_revision", return_value="guard"), \
                patch.object(edit.keep, "keep"), patch.object(edit, "_validate_candidate", return_value=[]), \
                patch.object(board, "_validate_before_save"), patch.object(edit, "_ask_json", side_effect=AssertionError):
            write("Original")
            self.assertEqual(edit.run(dict(body, deliveryRevision="old"))[0], 409)
            self.assertEqual(edit.run(dict(body, text={"link":"replace"}))[0], 400)
            code, saved = edit.run(body)
            self.assertEqual(code, 200, saved)
            self.assertEqual(read(), "New")
            self.assertEqual(edit.run(dict(undo=saved["undo_id"]))[0], 200)
            self.assertEqual(read(), "Original")
            code, saved = edit.run(body)
            stale = board.load()
            write("Posted", True)
            self.assertEqual(edit.run(dict(undo=saved["undo_id"]))[0], 409)
            self.assertEqual(edit.run(body)[0], 409)
            with self.assertRaises(ValueError):
                board.save(stale, require_current=True)
            self.assertEqual(read(), "Posted")

    def test_legacy_launch_preference_keeps_user_data(self):
        self.s.configure(dict(DEFAULTS, home=False), 1, 1)
        self.assertFalse(self.s.current_preferences()[1]["home"])

    def test_delivery_week_calendar_and_revision(self):
        import calendar_sync
        import render_week
        from datetime import timedelta
        (settings.STATE_DIR/"board.json").write_bytes((ROOT/"core/setup/sample-board.json").read_bytes())
        revision = app.command({"action":"delivery"})["revision"]
        query = dict(action="delivery", room="week", revision=revision)
        monday = settings.today() - timedelta(days=settings.today().weekday())
        calendar = {"events":[dict(date=monday.isoformat(), id="a", at="10:30",
                                   title="Review", work=True, private="NEVER", join="https://example.org/join")]}
        calendar.update({"from":monday.isoformat(), "to":(monday + timedelta(days=4)).isoformat(),
                         "off_days":[monday.isoformat(), "2099-12-31"]})
        notes = {"a":dict(state="unread", refs=["READ-GAP"], notes=dict(title="Notes", url="https://example.org/n"))}
        with patch.object(calendar_sync, "load_raw", return_value=calendar), \
             patch.object(calendar_sync, "minutes", return_value=notes), \
             patch.object(render_week, "over", return_value=True):
            week = app.command(query)
            self.assertTrue(week["calendar"])
            self.assertEqual(len(week["days"]), 5)
            event, = week["days"][0]["events"]
            self.assertEqual(event["read"], "unread")
            self.assertEqual(event["refs"], ["READ-GAP"])
            self.assertEqual(event["notes"], notes["a"]["notes"])
            self.assertNotIn("join", event)
            self.assertNotIn("NEVER", json.dumps(week))
            self.assertEqual(week["offDays"], [monday.isoformat()])
            next_week = app.command(dict(query, offset=1))
            self.assertFalse(next_week["calendar"])
            self.assertFalse(any(day["events"] for day in next_week["days"]))
            self.assertEqual(app.dispatch(dict(query, offset=53))[0], 400)
            self.assertEqual(app.dispatch(dict(query, revision="stale"))[0], 409)

    def test_find_ticket_without_open_jobs(self):
        fixture = settings.STATE_DIR / "board.json"
        data = {"next_id": 1, "tickets": [{"ref": "Books", "id": "1234567890123456", "items": [],
                 "title_ja": "【返却】本の返却について", "internal_ticket": {
                    "url": "https://app.asana.com/1/1234567890123456/task/2222222222222222",
                    "build": {"kt": "DEV-4400", "engineer": "Alex Example"}},
                 "events": [{"who": "Riley", "what": "Available for testing",
                             "source_url": "https://example.slack.com/archives/D11111111/p1700000000000000"}],
                 "private": "excludedtoken"}]}
        fixture.write_text(json.dumps(data))
        self.s.shadow(fixture)
        rev = app.delivery_revision()
        def find(q):
            return app.dispatch(dict(action="findTickets", query=q, revision=rev))
        for query in ("ＡＬＥＸ", "dev–4400", "2222222222222222", "Riley testing",
                      "https://app.asana.com/1/1111111111111111/project/4444444444444444/task/1234567890123456?focus=true",
                      "【返却】本の返却について??",
                      "https://team.slack.com/archives/D11111111/p1700000000000000?thread_ts=100"):
            status, result = find(query)
            self.assertEqual(status, 200)
            self.assertEqual(list(result["matches"]), ["Books"], query)
            self.assertNotIn("Available", str(result))
        for query in ("excludedtoken", "4444444444444444", "Alex missing", "??"):
            self.assertFalse(find(query)[1]["matches"])
        self.assertEqual(find("x"*2049)[0], 400)
        fixture.write_text(json.dumps({"next_id": 1, "tickets": []}))
        self.assertEqual(find("Riley")[0], 409)
        self.s.shadow(fixture)
        rev = app.delivery_revision()
        self.assertFalse(find("Riley")[1]["matches"])

    def test_delivery_index_detail_and_scope(self):
        import render
        fixture = settings.STATE_DIR / "board.json"
        self.assertIsNone(app.command({"action":"delivery"})["revision"])
        data = json.loads((ROOT/"core/setup/sample-board.json").read_bytes())
        data["tickets"].append({"id":"quiet", "ref":"QUIET", "title_en":"Quiet ticket",
            "items":[], "prep":{"script":[{"lines":[{"ja_ruby":"{確認|かくにん}します"}]}]}})
        data["script"]["for_date"] = "2099-01-01"
        data["script"]["before_start"] = ["Check agenda", {"what":"Review items","private":"PRIVATE"}]
        data["sessions"][0].update(agenda=[{"topic":"Update","owner":"Jordan"}],
                                   timetable=[{"at":"11:30","what":"End","mine":True}], bring=["Notes"])
        data["milestones"] = [{"id":"release","name":"Release","target":"2099-01-02",
            "items":[3,8,8], "phases":[{"what":"Test","state":"now","items":[4]}],
            "tickets":[{"ref":"QUIET"}]}]
        data["prioritization"] = {"builds":[{"kt":"KT-00042", "ticket":"READ-GAP", "wave":"Wave 1",
            "wave_end":"2099-01-01", "why":"PRIVATE"}, {"kt":"OTHER", "ticket":"QUIET", "wave":"OTHER-WAVE"}]}
        t = data["tickets"][1]
        t["prep"]["explainer"] = {"if_asked":[{"q":"When?", "a":"Tomorrow", "extra":"PRIVATE"}],
                                  "facts":[{"label":"Scope","value":"Subset"}]}
        t["events"] = [{"on":"2026-10-24","at":"11:00","what":"Older"},
                       {"on":"2026-10-24","at":"12:00","what":"Newest","source_url":"https://example.org"}]
        t["items"][1]["steps"] = ["確認", "Test"]
        t["items"][1]["steps_done"] = {"確認":"2026-10-24 12:30"}
        t["items"][1]["after"] = 3
        t["items"][2]["after"] = 8
        destination = "https://example.org/reply"
        t["items"][2]["draft"] = {"target":"Review", "body_ruby":"{下書|したが}き", "link":destination, "extra":"PRIVATE"}
        t.setdefault("asana", {}).update(assignee="Alex", section="Review", due_on="2099-01-01", completed=False)
        fixture.write_text(json.dumps(data))
        index = app.command({"action":"delivery"})
        state = app.command({"action":"state"})
        self.assertEqual(index["revision"], state["deliveryRevision"])
        self.assertEqual(index["board"], render.stamp(False))
        self.assertEqual(len(index["tickets"]),len(data["tickets"]))
        self.assertTrue(index["tickets"][-1]["has_script"])
        self.assertEqual(index["script"]["before_start"], [{"what":"Check agenda"},{"what":"Review items"}])
        self.assertEqual(index["sessions"][0]["agenda"][0]["topic"], "Update")
        self.assertTrue(index["sessions"][0]["timetable"][0]["mine"])
        self.assertEqual(index["sessions"][0]["bring"],["Notes"])
        self.assertIn("dropped", [j["state"] for j in index["tickets"][0]["jobs"]])
        ms = index["milestones"][0]
        self.assertEqual((ms["done"], ms["total"], ms["items"]), (1, 2, ["3", "8"]))
        def read(ref):
            return app.command({"action":"delivery", "ref":ref, "revision":index["revision"]})["ticket"]
        active = read("READ-GAP")
        self.assertEqual((active["assignee"], active["section"], active["due_on"]), ("Alex","Review","2099-01-01"))
        self.assertNotIn("asana", active)
        self.assertTrue(active["stale"])
        self.assertEqual(active["events"][0]["what"], "Newest")
        self.assertEqual(active["milestones"], ["release"])
        self.assertEqual(active["prep"]["explainer"]["if_asked"][0]["a"], "Tomorrow")
        self.assertEqual(active["builds"][0]["wave"], "Wave 1")
        self.assertEqual(active["builds"][0]["wave_end"], "2099-01-01")
        self.assertEqual(len(active["builds"]), 1)
        self.assertEqual(active["jobs"][1]["steps"][0], dict(index=1,text="確認",done=True,
                                                              revision=render.step_revision("確認")))
        self.assertEqual(active["jobs"][1]["after"], "3")
        self.assertEqual(active["jobs"][2]["after"], "")
        quiet = read("QUIET")
        self.assertFalse(quiet["status_target"])
        self.assertEqual(quiet["prep"]["script"][0]["lines"][0]["ja_ruby"], "{確認|かくにん}します")
        self.assertEqual(quiet["milestones"], ["release"])
        for secret in ("PRIVATE","OTHER-WAVE","{確認|かくにん}します","{下書|したが}き"):
            self.assertNotIn(secret, str(index)+str(active))
        for secret in ("Newest","When?","Wave 1"):
            self.assertNotIn(secret, str(index))
        item = next(i for i in state["items"] if i["job"] == "5")
        draft = app.command({"action":"detail","id":item["id"]})["drafts"][0]
        self.assertEqual(draft["ruby"],"{下書|したが}き")
        self.assertEqual(draft["link"], destination)
        self.assertNotIn(destination, str(index)+str(state)+str(active))
        self.assertEqual(app.dispatch({"action":"delivery","ref":"missing"})[0],409)
        self.assertEqual(app.dispatch({"action":"delivery","ref":[]})[0],400)
        data["milestones"][0]["status"]="at-risk"
        fixture.write_text(json.dumps(data))
        with self.assertRaises(Conflict):
            read("QUIET")
        refresh = app.command({"action":"state","after":state["seq"]})
        self.assertNotEqual(refresh["deliveryRevision"],index["revision"])
        self.assertEqual(refresh["items"],[])
        fixture.unlink()
        self.assertEqual(app.dispatch({"action":"delivery"})[0],409)

    def test_scoped_handoff_rechecks_board_before_return_or_launch(self):
        import serve_ai
        fixture = settings.STATE_DIR / "board.json"
        fixture.write_bytes((ROOT/"core/setup/sample-board.json").read_bytes())
        data = json.loads(fixture.read_bytes())
        request = dict(ref="item:7", target="copy-brief", draft=1, deliveryRevision=app.delivery_revision())
        with patch.object(serve_ai.mcp_server.B, "load", return_value=data), patch.object(serve_ai, "_launch") as launch:
            code, brief = serve_ai.open_in_ai(request)
            self.assertEqual(code, 200)
            self.assertTrue(brief["portable"])
            self.assertIn("TARIFF-BACKDATE", brief["brief"])
            self.assertNotIn("REFUND-APPROVAL",brief["brief"])
            self.assertEqual(serve_ai.open_in_ai(dict(request, ref="board"))[0], 400)
            self.assertEqual(serve_ai.open_in_ai(dict(request, deliveryRevision="old"))[0], 409)
            with patch.object(app, "delivery_revision", side_effect=[request["deliveryRevision"],"changed"]):
                self.assertEqual(serve_ai.open_in_ai(dict(request, target="cursor", reviewed="approved"))[0], 409)
            launch.assert_not_called()

    def test_weekly_huddle_uses_current_states_and_local_week(self):
        import meeting_book
        day = meeting_book.datetime(2027, 1, 1).date()
        data = {"tickets": [{"ref": "One", "items": [
            dict(title="Call", state="todo", due_by="2027-01-04", note="private"),
            dict(title="Review", state="waiting", waits_on={"who": "Owner"}),
            dict(title="Ship", state="sent", closed_at="2026-12-28T00:01:00+09:00"),
            dict(title="Past", state="done", closed_at="2026-12-27T23:59:59+09:00"),
            dict(title="Opened again", state="todo", closed_at="2026-12-31"),
            dict(title="Cancelled", state="dropped", closed_at="2026-12-31"),
        ]}]}
        weekly = meeting_book.weekly_work(data, day)
        self.assertEqual(weekly["since"], "2026-12-28")
        self.assertEqual([x["title"] for x in weekly["finished"]], ["Ship"])
        self.assertEqual(weekly["waiting"][0]["who"], "Owner")
        self.assertEqual([x["title"] for x in weekly["active"]], ["Call", "Opened again"])
        self.assertNotIn("private", str(weekly))
        self.s.configure(dict(DEFAULTS, theme="sheep"), 1, 0)

    def test_meeting_history_follows_verified_script_only(self):
        from datetime import datetime, timedelta
        import meeting_book
        now = datetime(2026, 10, 5, 10, 45, tzinfo=settings.tz())
        day = now.date().isoformat()
        doc = dict(next_id=1, script=dict(for_date=day, at="10:30", built_at=day+"T08:00"),
                   tickets=[dict(id=ref, ref=ref, title_en=ref, items=[], internal_ticket={"name": "Private"},
                                 prep=dict(order=n, script=[dict(lines=[dict(en="Say "+ref)])]))
                            for n, ref in [(2, "Second"), (1, "First")]],
                   sessions=[dict(title="Review", date=day, at="10:30", minutes=30),
                             dict(title="Later", date=day, at="13:00", agenda=[dict(topic="Discuss")])])
        doc["tickets"][0]["last_activity"] = {"at": day+"T09:00"}
        board = settings.STATE_DIR / "board.json"
        def write(data):
            board.write_text(json.dumps(data))
            self.s.shadow(board)
        def read(**extra):
            return app.command(dict(action="meetings", revision=app.delivery_revision(), **extra))
        write(doc)
        with patch.object(settings, "now", return_value=now):
            index = read()
            self.assertNotIn("Say First", str(index))
            self.assertEqual(len(index["meetings"]), 2)
            row = next(r for r in index["meetings"] if r["kind"] == "main")
            self.assertEqual((row["count"], row["review"]), (2, 1))
            self.assertLess(index["now"], row["end"])
            card = read(id=row["id"])["meeting"]
            self.assertEqual([v["ref"] for v in card["lines"]], ["First", "Second"])
            self.assertNotIn("Private", str(card))
            self.assertNotIn("Later", str(card))
            path = settings.STATE_DIR / "meeting-scripts.json"
            self.assertTrue(path.is_file() and not path.is_symlink())
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o077, 0)
            self.assertNotIn(self.s.identity, path.read_text())
            with self.assertRaises(Conflict):
                meeting_book.read(self.s, {"revision":"old"}, index["revision"])
        write(dict(tickets=[], next_id=1))
        with patch.object(settings, "now", return_value=now+timedelta(hours=1)):
            self.assertEqual([r["id"] for r in read()["meetings"]], [row["id"]])
            self.assertEqual(read(id=row["id"])["meeting"], card)
        with patch.object(settings, "now", return_value=now+timedelta(days=181)):
            self.assertEqual(read()["meetings"], [])
        doc["sessions"].append(dict(date=day, at="10:30", title="Concurrent"))
        self.assertEqual(next(iter(meeting_book.project(doc, day).values()))["warning"], "Confirm meeting")

    def test_upgrade_preserves_custom_today_order(self):
        old = ["Updates", "Open", "Archived", "Briefing", "Closed", "Waiting", "To do",
               "On hold", "Due today", "Drafts"]
        (self.s.path.parent / "tab-order.json").write_text(json.dumps({"today": old}))
        self.assertEqual(app._tab_order(self.s)["today"], old[:2] + ["My Work"] + old[2:])

    def test_saved_tabs_reject_unknown_or_repeated_keys(self):
        order = ["Archive", "Upcoming", "All tickets"]
        req = dict(action="tabOrder", group="meetings", order=order)
        self.assertEqual(app.dispatch(req)[0], 200)
        self.assertEqual(app.command(dict(action="state", after=0))["tabOrder"]["meetings"], order)
        for invalid in (order[:-1], order[:1]*3, order+["other"], ["*", *order[1:]]):
            self.assertEqual(app.dispatch(dict(req, order=invalid))[0], 400)
        self.assertEqual(app._tab_order(self.s)["meetings"], order)

    def test_preview_and_approved_handoff_are_scoped(self):
        import serve_ai
        day = "2026-10-05"
        data = dict(next_id=2, script=dict(for_date=day, at="10:30"),
                    tickets=[dict(id="B", ref="Books", prep=dict(script=[dict(lines=[dict(en="Ready")])]),
                                  items=[dict(id=1,title="Excluded job")])],
                    sessions=[dict(date=day, at="09:00", title="Other room"),
                              dict(date=day, at="10:30", title="Library", notes=["Private"])])
        (settings.STATE_DIR / "board.json").write_text(json.dumps(data))
        request = dict(ref="ticket:Books", mode="script", deliveryRevision="current")
        with patch.object(app, "delivery_revision", return_value="current"), \
             patch.object(serve_ai.mcp_server.B, "load", return_value=data), \
             patch.object(settings, "TMP_DIR", self.home/"tmp"), \
             patch.object(serve_ai, "_launch", return_value=(True,"Launched",False)) as launch:
            code, result = serve_ai.open_in_ai(dict(request, target="copy-brief"))
            self.assertEqual(code, 200)
            self.assertIn("Library", result["brief"])
            self.assertIn("Ready", result["brief"])
            for other in ("Private", "Excluded job", "Other room"):
                self.assertNotIn(other, result["brief"])
            launch.assert_not_called()
            approved = "私のメモ · approved only"
            for target in ("codex", "claude-code", "claude-desktop", "cursor", "grok-build"):
                req = dict(request, target=target, reviewed=approved)
                code, result = serve_ai.open_in_ai(req)
                self.assertEqual(code, 200)
                dest, pointer, session = launch.call_args.args
                self.assertEqual((dest, session), ("cursor" if target=="grok-build" else target, ""))
                self.assertEqual(result["instructions"],pointer)
                self.assertNotIn(approved, pointer)
                self.assertEqual(Path(result["context_file"]).read_text(), approved)
            launch.reset_mock()
            for change, code in (({"reviewed":" "}, 400), ({"images":[{}]}, 400),
                                 ({"deliveryRevision":"expired"}, 409), ({"ref":"ticket:gone"}, 400)):
                self.assertEqual(serve_ai.open_in_ai(dict(req, **change))[0], code)
            launch.assert_not_called()

    def test_delivery_read_race_rejects_stale_stamp(self):
        fixture = settings.STATE_DIR / "board.json"
        fixture.write_bytes((ROOT / "core/setup/sample-board.json").read_bytes())
        previous = app.command({"action":"delivery"})
        original = self.s.ticket_view
        def change(*args):
            result=original(*args)
            fixture.write_bytes(fixture.read_bytes()+b" ")
            return result
        with patch.object(self.s, "ticket_view", side_effect=change):
            self.assertEqual(app.dispatch({"action":"delivery", "ref":"READ-GAP", "revision":previous["revision"]})[0],409)

    def test_colors_follow_project_without_exporting_its_settings(self):
        cfg = {"priority_colors": {"Priority": "blue", "Other": "indigo", "Invalid": "url(test)"},
               "status_field": {"options": {"Review": {"color": "green", "gid": "private"}}}}
        result = {"tickets": [{"priority": "Priority "}, {"priority": "Invalid"}]}
        detail = {"ticket": {"priority": "Other", "status": "Review"}}
        with patch.object(settings, "section", return_value=cfg):
            app._asana_colors(result)
            app._asana_colors(detail)
        self.assertEqual(result["tickets"], [{"priority": "Priority ", "priority_color": "blue"}, {"priority": "Invalid"}])
        self.assertEqual(detail["ticket"], dict(priority="Other", status="Review", priority_color="indigo", status_color="green"))

    def test_text_size_is_optional_and_bounded(self):
        for rev, size in enumerate(("small", "standard", "large"), 1):
            self.s.configure(dict(DEFAULTS, textSize=size), rev, 0)
            self.assertEqual(self.s.snapshot()["prefs"]["textSize"], size)
        for bad in (None, 2, "huge"):
            with self.assertRaises(ValueError):
                self.s.configure(dict(DEFAULTS, textSize=bad), 4, 0)
        self.s.configure(DEFAULTS, 4, 0)

    def test_original_theme_catalog_and_inherited_changes(self):
        import render_dialogs
        from workspace_store import DESK_THEMES
        self.assertEqual(tuple(k for k, _, _ in render_dialogs.THEMES), DESK_THEMES)
        page = (ROOT/"core/static/workspace.html").read_text()
        style = (ROOT/"core/static/workspace-themes.css").read_text()
        rev = 1
        for name in DESK_THEMES:
            with self.subTest(name=name):
                self.assertIn(f'<option value="{name}">', page)
                self.assertIn(f"[data-theme={name}]", style)
                self.s.configure(dict(DEFAULTS, theme=name), rev, rev)
                rev += 1
                self.assertEqual(self.s.snapshot()["prefs"]["theme"], name)
        path = self.home/"state/prefs.json"
        with patch.object(app,"legacy",return_value=True), \
             patch("serve_agent.sync_status_info",return_value=("Checked", "ok")), \
             patch.object(settings, "auto_sweep_mins",return_value=0):
            with Store(self.home/"state").open(write=True) as db:
                db.execute("DELETE FROM prefs")
            path.write_text(json.dumps({"desk-theme":"christmas","other":"excluded"}))
            first = app.command({"action":"state"})
            self.assertEqual(first["deskTheme"], "christmas")
            self.assertEqual(first["prefs"]["theme"], "desk")
            self.assertNotIn("excluded", str(first))
            for name,expected in (("yoru","yoru"),("unknown","plain")):
                path.write_text(json.dumps({"desk-theme":name}))
                current = app.command({"action":"state","after":first["seq"]})
                self.assertTrue(current["same"])
                self.assertEqual(current["deskTheme"],expected)

    def test_health_on_unchanged_board(self):
        import serve_agent
        with patch.object(app, "legacy", return_value=True), \
             patch.object(serve_agent, "sync_status_info", return_value=("Up to date", "ok")), \
             patch.dict(serve_agent.job, {}, clear=True), \
             patch.dict(serve_agent.cal, {"state": "idle"}), \
             patch.dict(serve_agent.scout_state, {"state": "idle"}), \
             patch.object(settings, "auto_sweep_mins", return_value=0):
            after = self.s.snapshot()["seq"]
            def check():
                result = app.command({"action": "state", "after": after})
                self.assertTrue(result["same"])
                return result
            serve_agent.set_job("failed", "Display failed")
            self.assertTrue(check()["legacyWarning"])
            self.assertIn("failed", check()["legacyCheck"])
            serve_agent.set_job("needs_login")
            self.assertIn("Sign in", check()["legacyCheck"])
            serve_agent.set_job("failed", kind="ask")
            self.assertFalse(check()["legacyWarning"])
            serve_agent.scout_state["state"] = "waiting"
            self.assertTrue(check()["legacyWarning"])
            serve_agent.cal["state"] = "failed"
            self.assertTrue(check()["calendarBehind"])

    def test_meeting_receipt_matches_calendar_and_backoff(self):
        from datetime import datetime, timedelta, timezone
        import calendar_sync
        import serve_agent
        end = datetime(2026, 12, 24, 11, 0, tzinfo=timezone.utc)
        checked = end + timedelta(seconds=40)
        with patch.object(calendar_sync, "_awaiting_notes", return_value=[end]), \
             patch.object(calendar_sync, "seen_at", return_value=checked.isoformat()), \
             patch.object(app, "legacy", return_value=True), \
             patch.object(serve_agent, "sync_status_info", return_value=("Checked", "ok")), \
             patch.dict(serve_agent.cal, {"state":"idle", "limited_until":0, "retry_after":0}), \
             patch.object(settings, "now", return_value=checked), \
             patch.object(settings, "auto_sweep_mins", return_value=5):
            def plan():
                return app.command({"action":"state", "after":self.s.snapshot()["seq"]})["calendarPlan"]
            receipt = plan()
            self.assertEqual(receipt["waiting"], 1)
            self.assertEqual(receipt["checked"], int(checked.timestamp()))
            self.assertEqual(receipt["next"], int(end.timestamp()) + 120)
            self.assertFalse(calendar_sync.due(end + timedelta(seconds=119)))
            self.assertTrue(calendar_sync.due(end + timedelta(seconds=120)))
            retry = int(end.timestamp()) + 900
            serve_agent.cal.update(state="failed", limited_until=retry)
            self.assertEqual(plan()["next"], retry)
            self.assertTrue(plan()["failed"])
            with patch.object(settings, "auto_sweep_mins", return_value=0):
                self.assertIsNone(plan()["next"])
            weekend = end + timedelta(days=2)
            self.assertEqual(calendar_sync.check_plan(weekend)["next"],
                             int((end + timedelta(days=4)).replace(hour=7).timestamp()))

    def test_resume_after_restart_and_retry_deadline(self):
        self.source()
        self.assertIsNone(self.s.claim(299))
        job = self.s.claim(300)
        self.assertEqual(job["cursor"], "next")
        reopened = Store(self.home/"state")
        self.assertIsNone(reopened.claim(310))
        reclaimed = reopened.claim(500)
        self.assertEqual(0, self.s.finish(job, 501, result("stale")))
        reopened.finish(reclaimed, 502, error=connectors.ConnectorError("rate_limit","Wait",80))
        self.assertIsNone(self.s.claim(581,"team.work"))
        j = self.s.claim(582,"team.work")
        self.assertEqual(j["cursor"], "next")
        self.assertEqual(j["checked"], 0)
        self.assertEqual(self.s.detail(1)["title"], "New task")

    def test_cannot_advance_partial_or_failed_page(self):
        self.source()
        j = self.s.claim(300)
        self.s.finish(j, 302, dict(result("Incomplete", "skip"), complete=False))
        again = self.s.claim(400)
        self.assertEqual(again["cursor"], "next")
        self.assertEqual(self.s.detail(1)["title"], "New task")
        multi = result("Crash")
        multi["items"].append({"id":"2"})
        with self.assertRaises(KeyError):
            self.s.finish(again, 404, multi)
        self.assertEqual(self.s.detail(1)["title"], "New task")

    def test_deleted_and_disconnected_preserve_notes(self):
        src = self.source()
        before = self.s.snapshot()
        self.s.edit("note",dict(self.s.detail(1),note="Private"),1)
        self.s.finish(self.s.claim(300),301,{"complete":True,"items":[{"deleted":True,"id":"1"}]})
        self.assertEqual(self.s.detail(1)["source"],"local")
        self.assertEqual(self.s.detail(1)["note"],"Private")
        pending = self.s.claim(620)
        self.s.remove(src["id"],src["generation"],621)
        self.s.finish(pending,622,result("Late"))
        self.assertNotIn("Late",str(self.s.snapshot(before["seq"])))
        self.assertNotIn("Private",str(self.s.snapshot()["items"][0].get("note")))

    def test_review_only_rendered_updates_and_protect_later_replies(self):
        self.source()
        batch = result("Changed")
        batch["items"].extend(result(f"Reply {i}", identifier=str(i))["items"][0] for i in (2, 3))
        self.s.finish(self.s.claim(300), 301, batch)
        seq = self.s.snapshot()["seq"]
        self.s.finish(self.s.claim(601), 602, result("Newer reply"))
        with self.assertRaises(ValueError):
            self.s.edit("review", {"through": seq, "ids": [2, False]}, 603)
        self.assertEqual(self.s.snapshot(seq)["seen"], [])
        app.command({"action": "review", "through": seq, "ids": [1, 2]})
        self.assertEqual(self.s.snapshot(seq)["seen"], [2])
        current = self.s.snapshot()
        self.assertEqual({i["id"] for i in current["items"] if i["seen"] < i["seq"]}, {1, 3})
        app.command({"action": "review", "through": seq, "ids": [1, 2]})
        self.assertTrue(self.s.snapshot(current["seq"])["same"])

    def test_read_and_edit_conflict(self):
        self.source()
        row = self.s.detail(1)
        self.s.edit("note",dict(row,note="Saved only here"),5)
        seq = self.s.snapshot()["seq"]
        self.s.finish(self.s.claim(300),310,result("Reply received"))
        with self.assertRaises(Conflict):
            self.s.edit("note",dict(row,note="outdated"),315)
        self.s.edit("read",{"through":seq},320)
        delta = self.s.snapshot(seq)
        self.assertEqual(len(delta["items"]),1)
        self.assertTrue(delta["items"][0]["stale"])
        self.assertNotIn(1,delta["seen"])
        self.assertNotIn("Saved only here",str(delta))
        self.assertEqual(self.s.detail(1)["note"],"Saved only here")

    def test_duplicate_quiet_and_cursor_reset(self):
        self.source()
        j = self.s.claim(300)
        before = self.s.snapshot()["seq"]
        self.assertEqual(self.s.finish(j,310,result()),0)
        self.assertEqual(self.s.snapshot(before)["items"],[])
        self.assertTrue(self.s.snapshot(self.s.snapshot()["seq"])["same"])
        self.s.finish(self.s.claim(620),621,error=connectors.ConnectorError("cursor","Expired"))
        self.assertIsNone(self.s.claim(700)["cursor"])

    def test_disabled_and_independent_capabilities(self):
        self.source()
        self.s.connect(dict(SERVER,capabilities={"chat":{}}),"chat","Teams",result("Reply"),None,10)
        self.s.configure(dict(DEFAULTS,interval=0),1,50)
        self.assertIsNone(self.s.claim(1200))
        j = self.s.claim(1201,"team.work")
        self.s.finish(j,1202,error=connectors.ConnectorError("permission","Denied"))
        self.assertEqual([i["title"] for i in self.s.snapshot()["items"]],["Reply"])
        self.assertEqual(self.s.claim(1205,"team.chat")["account"],"team")
        with self.assertRaises(Conflict):
            self.s.configure(DEFAULTS,1,1000)

    def test_reset_from_a_newer_sequence_keeps_settings_available(self):
        state = app.command({"action": "state", "after": 999})
        self.assertTrue(state["reset"])
        self.assertIn("presets", state)
        self.assertIn("catalog", state)
        self.assertNotIn("catalog", app.command({"action": "state", "after": state["seq"]}))

    def test_page_claim_is_single_flight(self):
        self.source()
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            jobs = list(pool.map(self.s.claim,[400]*6))
        self.assertEqual(sum(x is not None for x in jobs),1)

    def test_preview_cannot_tick_edit_or_return_text_after_board_changes(self):
        import quick_edit
        task = {"id": 7, "state": "todo"}
        def check(answer, times):
            with patch.object(quick_edit, "_ask_json", return_value=(answer, None)) as model, \
                    patch.object(quick_edit, "_board_mtime", side_effect=times), \
                    patch.object(quick_edit, "_apply_tick") as tick:
                parsed, (status, data) = quick_edit._ask_or_answer(
                    "", "", "", [{}], {"items": [task]}, reply_job=task, preview_only=True)
                self.assertTrue(model.call_args.kwargs["preview_only"])
                tick.assert_not_called()
                self.assertIsNone(parsed)
                self.assertEqual(status, 409)
                self.assertNotIn("reply_preview", data)
        check(dict(action="edit", steps=["Moved"]), [1])
        check(dict(action="answer", tick={"mode": "done"}), [1])
        check(dict(action="answer", reply_text="Old draft"), [1, 2])

    def test_reply_preview_is_separate_from_explanation_and_never_guesses_a_destination(self):
        import quick_edit
        task = {"id": 7, "state": "todo"}
        url = "https://example.org/task"
        ticket = {"asana_url": url, "items": [task]}
        answer = dict(action="answer", headline="Review before sending.", reply_text="Hello.", reply_link=url)
        def preview():
            with patch.object(quick_edit, "_ask_json", return_value=(answer, None)):
                _, (code, result) = quick_edit._ask_or_answer("", "", "", [{}], ticket, reply_job=task)
            self.assertEqual(code, 200)
            return result.get("reply_preview")
        self.assertEqual(preview(), {"text": "Hello.", "link": url})
        answer["reply_link"] = "https://example.org/another-task"
        self.assertEqual(preview()["link"], "")
        for state in ("hold", "waiting", "done"):
            task["state"] = state
            self.assertIsNone(preview())

    def test_draft_only_delta_is_private_and_invalidates_open_edit(self):
        import board
        data = json.loads((ROOT/"core/setup/sample-board.json").read_bytes())
        job = next(j for _,j in board.items(data) if j.get("state","todo")=="todo"
                   and any(board.unsent(d) for d in board.drafts(j)))
        fixture = self.home/"state"/"board.json"
        fixture.write_text(json.dumps(data))
        self.s.shadow(fixture)
        before = self.s.snapshot()
        old = next(r for r in before["items"] if r["job"]==str(job["id"]))
        draft = next(d for d in board.drafts(job) if board.unsent(d))
        draft["body_en"] = "Updated private wording"
        fixture.write_text(json.dumps(data))
        delta = app.command({"action":"state","after":before["seq"]})
        self.assertEqual(len(delta["items"]),1)
        current = delta["items"][0]
        self.assertNotEqual(old["revision"],current["revision"])
        self.assertNotIn(draft["body_en"], str(delta))
        self.assertNotIn("drafts", self.s.detail(old["id"]))
        detail = app.command({"action":"detail","id":old["id"]})
        self.assertEqual(detail["drafts"][0]["en"], draft["body_en"])
        with self.assertRaises(Conflict):
            self.s.edit("done",old,2)

    def test_backup_and_shadow_fidelity(self):
        raw = (ROOT/"core/setup/sample-board.json").read_bytes()
        fixture = self.home/"state"/"board.json"
        fixture.write_bytes(raw)
        self.s.shadow(fixture)
        seq = self.s.snapshot()["seq"]
        self.s.shadow(fixture)
        self.assertTrue(self.s.snapshot(seq)["same"])
        target = self.home/"snapshot.db"
        self.s.backup(target)
        with closing(sqlite3.connect(target)) as copy:
            self.assertEqual(raw,zlib.decompress(copy.execute("SELECT data FROM shadow").fetchone()[0]))
        with self.assertRaises(FileExistsError):
            self.s.backup(target)
        target.unlink()

    def test_pause_for_different_account_invalidates_inflight_results(self):
        self.source()
        j = self.s.claim(300)
        self.s.pause_account("team",301)
        self.s.finish(j,302,result("Former account"))
        self.assertIsNone(self.s.claim(600,"team.work"))
        self.assertEqual(self.s.snapshot()["items"],[])
        self.assertTrue(self.s.snapshot()["sources"][0]["blocked"])

    def test_replay_across_roles(self):
        # 60 independent receipt/duplicate/review cycles, with no model calls.
        self.source()
        for i in range(60):
            with self.subTest(i=i):
                now=900*(i+1)
                self.s.configure(dict(DEFAULTS,role=("cdl","ce","custom")[i%3]),i+1,now)
                next_result=result("Latest reply "+str(i),cursor=str(i))
                j=self.s.claim(now)
                self.assertEqual(self.s.finish(j,now,next_result),1)
                self.assertEqual(self.s.finish(self.s.claim(now+400),now+401,next_result),0)
                self.assertEqual(self.s.detail(1)["title"],"Latest reply "+str(i))
                self.s.edit("read",dict(through=self.s.snapshot()["seq"]),now+410)
                self.assertEqual(len(self.s.snapshot()["items"]),1)

    def test_preview_accept_and_stale_replacement(self):
        os.environ["DANDORI_MCP_TEAM_ENDPOINT"] = SERVER["endpoint"]
        body = dict(account="team",feature="work",label="Tasks",binding=CFG["capabilities"]["work"])
        with patch.object(app,"_fetch",return_value=result()):
            d = app.command(dict(body,action="preview"))
            self.assertFalse(self.s.snapshot()["sources"])
            app.command(dict(action="connect",token=d["token"]))
            self.assertEqual(app.dispatch(dict(action="connect",token=d["token"]))[0],409)
        with patch.object(app,"_fetch",side_effect=[result(), result("Changed")]):
            d = app.command(dict(body,action="preview"))
            with self.assertRaises(Conflict):
                app.command(dict(action="connect",token=d["token"]))
        self.assertEqual(self.s.detail(1)["title"],"New task")

    def test_packets_have_no_notes_and_no_hidden_calls(self):
        self.s.edit("add",{"title":"Check https://example.org/secret"},1)
        self.s.edit("note",dict(self.s.detail(1),note="do not share"),2)
        payload = {"action":"packet","id":1,"revision":self.s.detail(1)["revision"],"question":"Help"}
        self.assertEqual(app.dispatch(payload)[0],409)
        self.s.configure(dict(DEFAULTS,ai="chatgpt"),1,5)
        serialized = str(app.command(payload))
        self.assertNotIn("do not share",serialized)
        self.assertNotIn("/secret",serialized)
        self.assertEqual(app.dispatch(dict(payload,action="ask",approved=True))[0],400)

    def test_ai_scope_is_atomic_and_stale_consent_is_rejected(self):
        self.source()
        self.s.edit("note", dict(self.s.detail(1), note="Never include my private note"), 1)
        self.s.configure(dict(DEFAULTS, ai="claude-code"), 1, 2)
        rev, access, data = self.s.evidence(1)
        self.assertEqual(set(access), {"ai","role"})
        self.assertTrue(set(data).isdisjoint({"note","drafts","prior","url","config","cursor"}))
        self.assertNotIn("Never include", str(data))
        payload = dict(action="ask", id=1, revision=data["revision"], edit=data["edit"],
                       question="What changed?", approved=True, profile=rev)
        def revoke(*args):
            self.s.configure(dict(DEFAULTS, ai="chatgpt"), rev, 3)
            return "Answer generated after the target changed"
        with patch("workspace_ai.summarize", side_effect=revoke) as client:
            self.assertEqual(app.dispatch(dict(payload,profile=rev-1))[0],409)
            client.assert_not_called()
            self.assertEqual(app.dispatch(payload)[0],409)
            client.assert_called_once()
            self.assertEqual(app.dispatch(dict(payload, action="packet"))[0],409)

    def test_cached_answer_invalidated_by_change(self):
        self.source()
        self.s.configure(dict(DEFAULTS,ai="claude-code"),1,0)
        payload = {"action":"ask","id":1,"revision":self.s.detail(1)["revision"],
                   "question":"Help","edit":0,"approved":True}
        with patch("workspace_ai.summarize",return_value="Review") as call:
            self.assertFalse(app.command(payload)["cached"])
            self.assertTrue(app.command(payload)["cached"])
            call.assert_called_once()
            self.s.finish(self.s.claim(400),405,result("Revised"))
            self.assertEqual(app.dispatch(payload)[0],409)

    def test_local_oauth_profile_and_managed_policy(self):
        public = dict(endpoint=SERVER["endpoint"],issuer="https://login.example.org",
                      authorization_endpoint="https://login.example.org/authorize",
                      token_endpoint="https://login.example.org/token",client_id="test",scope="tasks.read")
        folder=self.home/"connections"
        folder.mkdir()
        (folder/"team.json").write_text(json.dumps(public))
        self.assertTrue(app.catalog()["team"]["oauth"])
        os.environ["DANDORI_MANAGED"]="1"
        self.assertFalse(app.catalog())
        os.environ["DANDORI_MCP_TEAM_ENDPOINT"]=SERVER["endpoint"]
        os.environ["DANDORI_MCP_TEAM_TOKEN"]="fixture"
        self.assertEqual(app.resolve_token("team","https://other.example.org/mcp"),"")
        self.assertNotIn("fixture",str(app.command({"action":"state"})))


if __name__=="__main__":
    unittest.main()
