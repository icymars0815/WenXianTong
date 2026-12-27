"""Five everyday commands and the optional module boundary, with a fresh interpreter for import checks."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from tests.test_request_safety import LocalCase
from ablesci.cli import kytdl
from ablesci.cli.kytdl_client import ApiError


class HelpAndExtensions(unittest.TestCase):
    def help_text(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as caught:
            kytdl.main([*args])
        self.assertEqual(0, caught.exception.code)
        return out.getvalue()

    def test_help_is_short_and_every_command_is_discoverable(self):
        first = self.help_text("--help")
        every = self.help_text("--help-all")
        common = {"get", "task", "confirm", "status", "inbox"}
        self.assertEqual(common, {line.split()[0] for line in first.splitlines() if line.startswith("  ") and "kytdl" not in line})
        for command in ("research", "search", "zotero", "benchmark-md", "challenge-md", "validate-md",
                        "recover", "library", "ai", "login", "sync", "import", "watch", "oa"):
            self.assertNotIn(command, first.split())
            self.assertIn(command, every.split())
        root = kytdl.parser("research")
        commands = root._subparsers._group_actions[0].choices
        for cmd in commands:
            self.assertIn(cmd, every.split())
            self.assertIn("kytdl " + cmd, self.help_text(cmd, "--help"))
        self.assertIn("--preview-id", self.help_text("confirm", "--help"))

    def test_core_through_delivery_without_extensions(self):
        # No patch made in this test process can hide an import already cached by another test.
        probe = """
import contextlib, io, json, sys, unittest
for module in ('cli.research', 'server.api_search', 'server.api_research', 'papers.discovery',
               'papers.screening', 'papers.research_store', 'papers.zotero_bridge', 'papers.knowledge',
               'papers.literature_search', 'papers.page_analysis'):
    sys.modules['ablesci.' + module] = None
from ablesci.cli import kytdl
from ablesci.papers import pubmed
from ablesci.website import reference_check
from unittest.mock import patch
with patch.object(pubmed, 'pubmed_get', return_value={'esearchresult': {'idlist': []}}) as request:
    reference_check.pubmed('10.1234/fixture')
    request.assert_called_once()
with contextlib.redirect_stdout(io.StringIO()) as out:
    result = kytdl.main(['research', 'list', '--json'])
assert result == 1 and json.loads(out.getvalue())['code'] == 'extension_unavailable'
from tests.test_mutual_aid import MutualAid
result = unittest.TextTestRunner().run(MutualAid('test_confirm_to_delivery_and_reuse'))
assert result.wasSuccessful()
"""
        proc = subprocess.run([sys.executable, "-c", probe], cwd=Path(__file__).resolve().parents[1],
                              capture_output=True, encoding="utf-8", errors="replace", timeout=65)
        self.assertEqual(0, proc.returncode, proc.stderr[-1300:])


class UnifiedDownloads(LocalCase):
    def test_short_and_full_output_share_creation_and_owner(self):
        refs = "10.1234/fiction\n10.1234/fiction"
        token = ("--request-id", "fictional-task-001")
        full = self.cli("get", refs, "--no-wait", *token)
        small = self.cli("get", refs, "--brief", "--no-wait", *token)
        same = self.cli("task", "create", refs, *token)
        for k in ("task_id", "request_id", "counts", "next_actions", "mode", "output", "batch_id"):
            self.assertEqual(full[k], small[k])
            self.assertEqual(full[k], same[k])
        self.assertEqual((1, 1, 2), (full["count"], full["skipped_duplicates"], full["total"]))
        snap = self.store.snapshot()
        self.assertEqual((1, 1, 1), tuple(len(snap[k]) for k in ("tasks", "batches", "items")))
        self.assertEqual(1, small["papers"][1]["duplicate_of"])
        self.assertEqual("pending", full["code"])

    def test_invalid_alias_or_watcher_cannot_create_a_task_or_authorize(self):
        for command in (("oa", "10.1234/one 10.1234/two", "--download"), ("oa", "bogus", "--download"),
                        ("task", "watch"), ("get", ""), ("get", " "), ("ai", "on", "--conf")):
            with self.subTest(command=command):
                with patch.object(self.client, "post", side_effect=AssertionError("unexpected post")):
                    result = self.cli(*command, code=1)
                self.assertFalse(result["ok"])
        self.assertFalse(self.store.snapshot().get("tasks"))

    def test_old_enabled_preference_does_not_make_connector_a_dependency(self):
        self.store.update_preferences(zotero_enabled=True)
        with patch("ablesci.flow.settings.zotero_module", return_value=None):
            self.assertEqual("unavailable", self.client.state()["zotero"]["state"])
            self.assertIsNone(self.pipeline.zotero_step())
            self.pipeline.notify_zotero_readiness()
            self.assertEqual({"local_miss": 1}, self.cli("get", "10.1234/fiction", "--mode", "local")["counts"])
            self.assertEqual(1, self.cli("task", "list")["tasks"][0]["total"])

    def test_get_returns_for_a_decision_while_other_papers_continue(self):
        with patch("ablesci.cli.kytdl.time.sleep", side_effect=AssertionError("waited past a decision")):
            reply = self.cli("get", "10.1234/new\n10.1234/one 10.1234/two", code=4)
        self.assertEqual((1, 1, "needs_action"), (reply["running"], reply["needs_action"], reply["event"]))
        self.assertEqual(["check_reference", "watch"], [s["action"] for s in reply["next_actions"]])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(4, kytdl.main(["task", "status", reply["task_id"]], self.client))
        for label in ("已取得 0/2", "待核实 0", "交付目录", "待补充引用", "kytdl task watch", reply["task_id"]):
            self.assertIn(label, out.getvalue())

    def test_no_suggested_increase_without_a_next_payment(self):
        from ablesci.flow import settings
        self.enable(10, 10)
        settings.record_spend(self.store, "default", 10)
        notice = self.pipeline.notify_spending_limit()
        self.assertFalse(notice["requires_user"])
        self.assertIsNone(notice["confirmation_command"])
        self.assertIsNone(notice["suggested_daily_cap"])
        self.assertFalse(any("调到" in e["message"] for e in self.server.notifier.inbox()))
        self.assertNotIn("daily_cap_reached", [r["kind"] for r in self.cli("status")["needs_user"]])

    def test_daily_output_preserves_long_inbox_messages_and_full_costs(self):
        self.enable(0)
        reply = self.cli("get", "10.1234/fiction", "--no-wait", "--budget", "40", "--max-reward", "20",
                         "--no-paid-download")
        tid, iid = reply["task_id"], reply["papers"][0]["id"]
        self.assertEqual(0, self.cli("inbox")["unread"])
        self.store.update(iid, oa_check=dict(status="not_oa"))
        from ablesci.flow import intake
        intake.next_screening(self.store)
        long_note = "请核对 " + "虚构标题" * 24 + "/最终文件.pdf"
        self.server.notifier.to_inbox("needs_action", iid, "核对", long_note)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            for args in (["status"], ["inbox"], ["confirm", tid, "--ids", iid]):
                self.assertEqual(0, kytdl.main(args, self.client))
        for field in ("今日已扣", "接管 开启", long_note, "仅预览", "任务上限 40", "单篇上限 20",
                      "禁用付费高速", "--preview-id", "有效期 300 秒"):
            self.assertIn(field, out.getvalue())
        self.assertFalse(self.store.get(iid)["request_confirmed"])

    def test_updated_task_and_account_notices_do_not_hide_other_unread_items(self):
        from ablesci.flow import tasks
        reply = self.cli("get", "10.1234/untouched", "--mode", "free", "--no-wait")
        tid, iid = reply["task_id"], reply["papers"][0]["id"]
        self.assertEqual(0, self.cli("inbox")["unread"])
        self.store.update(iid, oa_check=dict(status="failed"))
        tasks.refresh(self.store, "default", tid, notifier=self.server.notifier)
        before, = self.cli("inbox")["results"]
        self.assertEqual("needs_action", before["kind"])
        self.store.update(iid, oa_check=dict(status="not_oa"))
        tasks.refresh(self.store, "default", tid, notifier=self.server.notifier)
        n = self.server.notifier
        n.to_inbox("needs_action", "account:zotero:other:unavailable", "库存", "另一个账户的提醒")
        n.to_inbox("needs_action", "account:pipeline-restart", "重新启动", "确认原有设置")
        self.assertEqual(0, self.cli("inbox", "--ack")["acknowledged"])
        self.assertEqual(["task_update", "needs_action"], [m["kind"] for m in self.cli("inbox")["results"]])
        self.assertEqual(["另一个账户的提醒"], [m["message"] for m in n.inbox(active="other")])

    def test_an_older_service_cannot_ignore_the_confirmation_contract(self):
        from ablesci.cli.kytdl_client import Client

        for error in (None, ApiError("旧版没有该路由", 404)):
            client = Client(self.client.base, self.client.token_path)
            with patch.object(client, "get", return_value=dict(version="old"), side_effect=error), \
                    patch.object(client, "_send", return_value=dict(ok=True)) as sent:
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(1, kytdl.main(["login", "--json"], client))
                self.assertEqual("service_update_required", json.loads(out.getvalue())["code"])
                with self.assertRaises(ApiError):
                    client.post("/api/mcp/confirm", dict(confirmed=True))
                sent.assert_not_called()
                self.assertTrue(client.post("/api/shutdown", {})["ok"])
                self.assertEqual("/api/shutdown", sent.call_args.args[0])

    def test_account_and_consent_change_are_atomic(self):
        prefs = self.store.snapshot()["preferences"].copy()
        body = dict(enabled=True, confirmed=True, auto_confirm_max=10, daily_cap=20)
        for account, mode in (("alternate", body), ("default", dict(body, daily_cap=-1))):
            with self.assertRaises(ApiError):
                self.client.post("/api/preferences", dict(smart_mode=mode, disclaimer_ack=True, expected_account=account))
            self.assertEqual(prefs, self.store.snapshot()["preferences"])
        self.enable(10, 20)
        self.assertTrue(self.store.snapshot()["preferences"].get("disclaimer_ack"))
