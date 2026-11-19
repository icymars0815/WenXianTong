import hashlib
import json
import queue
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import MagicMock, patch

from ablesci.website.accounts import Accounts
from ablesci.server.app import make_server
from ablesci.flow.core import Store
from ablesci.flow.pipeline import (PIPELINE_RULES_VERSION, Pipeline, acquisition_state, gate, next_step, stage_of, DONE, WAITING, FULFILLED)
from ablesci.website.rejection_policy import REJECTION_RULES_VERSION
from tests.helpers import AUTO, AgentHarness, FILE, MATCH, NOW, URL, deciding, fulfilled, item, queued, waiting



class StageTests(unittest.TestCase):
    def test_stages(self):
        self.assertEqual("queued", stage_of(queued()))
        self.assertEqual("submitted", stage_of(waiting()))
        self.assertEqual("fulfilled", stage_of(fulfilled()))
        self.assertEqual("awaiting_decision", stage_of(deciding()))
        self.assertEqual("downloading", stage_of(fulfilled(status="downloading")))
        self.assertEqual("done", stage_of(item(website_status=DONE[0])))
        self.assertEqual("done", stage_of(deciding(adopt_action=dict(status="confirmed"))))
        self.assertEqual("demo", stage_of(dict(source="demo", status="ready")))

    def test_unknown_status_is_attention(self):
        self.assertEqual("attention", stage_of(item(website_status="审核中")))
        self.assertEqual("attention", stage_of(waiting(status="attention")))
        self.assertEqual("attention", stage_of(item(website_status="")))   # synced request without readable status

    def test_unconfirmed_actions_are_attention(self):
        for key in ("publish_action", "adopt_action", "reject_action"):
            for status in ("attempted", "uncertain"):
                self.assertEqual("attention", stage_of(deciding(**{key: dict(status=status)})), key)

    def test_published_item_without_site_status_is_submitted(self):
        self.assertEqual("submitted", stage_of(item(publish_action=dict(status="confirmed"))))

    def test_rejection_returns_to_submitted_until_fresh_sync(self):
        rejected = fulfilled(rejected_at="2026-10-19T11:00:00+00:00", website_status_time="2026-10-19T10:00:00+00:00")
        self.assertEqual("submitted", stage_of(rejected))
        rejected["website_status_time"] = "2026-10-19T11:05:00+00:00"
        self.assertEqual("fulfilled", stage_of(rejected))
        rejected["website_status"] = WAITING[0]
        self.assertEqual("submitted", stage_of(rejected))


class PublishGateTests(unittest.TestCase):
    def test_balances_do_not_change_the_answer_gate(self):
        for balance in (None, 10, 499, 500, 505, 510, 900):
            with self.subTest(balance=balance):
                account = dict(points=balance, last_sync_time=NOW.isoformat())
                self.assertFalse(gate([waiting("w1"), waiting("w2")], account)["blocked"])
                self.assertTrue(gate([fulfilled(), queued()], account)["blocked"])
                self.assertTrue(gate([deciding()], account)["blocked"])
                self.assertTrue(gate([fulfilled(status="downloading")], account)["blocked"])
                self.assertTrue(gate([fulfilled(status="retrying")], account)["blocked"])
                self.assertTrue(gate([fulfilled(status="attention", download_failure={"kind": "timeout"})], account)["blocked"])
                prefs = dict(AUTO, oa_first=False)
                opened = next_step([waiting("w1"), waiting("w2"), queued(request_reward=10)], account, prefs, NOW)
                self.assertEqual("publish", opened["action"])
                self.assertIn("没有待处理应助", opened["reason"])

    def test_every_answer_must_be_processed_and_a_new_answer_blocks_again(self):
        first = deciding("first")
        second = fulfilled("second", status="attention")
        self.assertEqual("first", gate([first, second])["item_id"])
        first["adopt_action"] = {"status": "confirmed"}
        self.assertEqual("second", gate([first, second])["item_id"])
        rejected = (NOW - timedelta(minutes=1)).isoformat()
        second.update(status="rejected", rejected_at=rejected)
        self.assertFalse(gate([first, second])["blocked"])
        second["website_status_time"] = NOW.isoformat()
        self.assertEqual("second", gate([first, second])["item_id"])
        self.assertEqual("download", next_step([first, second, queued()], {}, dict(AUTO, oa_first=False), NOW)["action"])

    def test_answer_in_download_backoff_still_holds_the_queue(self):
        answer = fulfilled(status="retrying", download_retry={"next_at": (NOW + timedelta(minutes=2)).isoformat()})
        planned = next_step([answer, queued()], dict(points=900), dict(AUTO, oa_first=False), NOW)
        self.assertEqual(("wait", answer["id"], False), (planned["action"], planned["item_id"], planned["requires_user"]))

    def test_site_gate_hold_waits_until_successful_sync(self):
        prefs = dict(AUTO, oa_first=False)
        hold = (NOW - timedelta(minutes=1)).isoformat()
        later = NOW.isoformat()
        account = dict(site_gate=hold, last_sync_time=hold)
        self.assertEqual("sync", next_step([queued()], account, prefs, NOW)["action"])
        account["last_sync_time"] = later
        self.assertTrue(gate([], account)["blocked"])
        step_ = next_step([queued()], account, prefs, NOW)
        self.assertEqual(("wait_user", True), (step_["action"], step_["requires_user"]))
        account["site_gate_ack_required"] = True
        account["last_sync_time"] = hold
        step_ = next_step([waiting(), queued()], account, prefs, NOW)
        self.assertEqual(("wait_user", True), (step_["action"], step_["requires_user"]))
        self.assertIn("手动同步", step_["reason"])
        account["last_sync_success_time"] = later
        self.assertEqual("publish", next_step([queued()], account, prefs, NOW)["action"])


class AttentionIsolationTests(unittest.TestCase):
    """H5: one attention item blocks only itself and the publish gate, never downloads/sync/decisions of the others."""
    def plan(self, items, account=None, prefs=None):
        return next_step(items, account or {}, dict(oa_first=False, **(prefs or {})), NOW)

    def bad(self):
        return waiting("bad", status="attention", note="出错了")

    def test_other_fulfilled_item_is_still_downloaded(self):
        step = self.plan([self.bad(), fulfilled("f2")])
        self.assertEqual(("download", "f2"), (step["action"], step["item_id"]))

    def test_sync_still_runs(self):
        old = dict(last_sync_time=(NOW - timedelta(minutes=30)).isoformat())
        self.assertEqual("sync", self.plan([self.bad(), waiting("w2")], old)["action"])

    def test_other_item_can_be_auto_adopted(self):
        self.assertEqual("adopt", self.plan([self.bad(), deciding("d2")], prefs=AUTO)["action"])

    def test_per_paper_attention_does_not_hold_other_publishes(self):
        # 2026-11-02: one stopped publish (Rice 2003, lookup mismatch) kept four confirmed requests queued indefinitely.
        stopped = queued("rice", status="attention", publish_blocked=True, publish_check=dict(kind="lookup_mismatch"))
        for bad in (self.bad(), stopped, queued("c2", status="attention", publish_blocked=True, publish_check=dict(kind="code2_other"))):
            step = self.plan([bad, queued("q2")], {"points": 900}, AUTO)
            self.assertEqual(("publish", "q2"), (step["action"], step["item_id"]), bad["id"])
            self.assertEqual("prepare", self.plan([bad, queued("q2")], {"points": 900})["action"])

    def test_account_wide_failures_still_hold_every_publish(self):
        for kind in ("restricted", "daily_limit", "email_unverified", "rules_required"):
            bad = queued("acct", status="attention", publish_blocked=True, publish_check=dict(kind=kind))
            step = self.plan([bad, queued("q2")], {"points": 900}, AUTO)
            self.assertEqual(("wait_user", "acct", True), (step["action"], step["item_id"], step["requires_user"]), kind)
        # a browser failure without a per-paper publish check (login lost, network) also holds the rest
        generic = queued("gen", status="attention", note="浏览器操作未完成", updated=(NOW - timedelta(minutes=5)).isoformat())
        step = self.plan([generic, queued("q2")], {"points": 900}, AUTO)
        self.assertEqual(("wait_user", "gen"), (step["action"], step["item_id"]))
        # ... but only for a while: a stale generic error (48e26a0ae5ca, 2026-11-02) must not stall the queue for good
        stale = dict(generic, updated=(NOW - timedelta(minutes=45)).isoformat())
        self.assertEqual(("publish", "q2"), (lambda s: (s["action"], s["item_id"]))(self.plan([stale, queued("q2")], {"points": 900}, AUTO)))

    def test_publish_retry_waits_then_runs(self):
        later = (NOW + timedelta(minutes=5)).isoformat()
        retry = queued("r", publish_retry=dict(count=1, next_at=later))
        step = self.plan([retry], {"points": 900}, AUTO)
        self.assertEqual(("wait", "r", False), (step["action"], step["item_id"], step["requires_user"]))
        # other confirmed items are not held by the waiting one
        self.assertEqual(("publish", "q2"), (lambda s: (s["action"], s["item_id"]))(self.plan([retry, queued("q2")], {"points": 900}, AUTO)))
        due = queued("r", publish_retry=dict(count=1, next_at=(NOW - timedelta(minutes=1)).isoformat()))
        self.assertEqual("publish", self.plan([due], {"points": 900}, AUTO)["action"])

    def test_attention_alone_still_asks_the_person(self):
        step = self.plan([self.bad()])
        self.assertEqual(("wait_user", "bad"), (step["action"], step["item_id"]))
        self.assertIn("出错了", step["reason"])


class NextStepTests(unittest.TestCase):
    def plan(self, items, account=None, prefs=None):
        return next_step(items, account or {}, dict(oa_first=False, **(prefs or {})), NOW)   # OA step has its own tests

    def test_priority_ordering(self):
        # A ready file can download while a different answer awaits a decision.
        layers = [waiting("bad", status="attention"), fulfilled("dl", status="downloading"), deciding(), fulfilled(), waiting(), queued()]
        expected = ["wait", "wait", "download", "download", "sync", "prepare", "idle"]
        reasons = []
        for count in range(len(layers) + 1):
            reasons.append(self.plan(layers[count:])["action"])
        self.assertEqual(expected, reasons)
        self.assertEqual("dl", self.plan(layers)["item_id"])
        self.assertEqual("dl", self.plan(layers[1:])["item_id"])
        self.assertEqual("publish", self.plan(layers[5:], prefs=AUTO)["action"])

    def test_attention_reason_and_requires_user(self):
        result = self.plan([waiting(status="attention", note="出错了")])
        self.assertTrue(result["requires_user"])
        self.assertIn("出错了", result["reason"])

    def test_sync_respects_interval(self):
        recent = dict(last_sync_time=(NOW - timedelta(minutes=3)).isoformat())
        old = dict(last_sync_time=(NOW - timedelta(minutes=11)).isoformat())
        self.assertEqual("idle", self.plan([waiting()], recent)["action"])
        self.assertEqual("sync", self.plan([waiting()], old)["action"])
        self.assertEqual("idle", self.plan([waiting()], old, dict(pipeline_sync_minutes=30))["action"])

    def test_sync_does_not_run_without_submitted_items(self):
        self.assertEqual("idle", self.plan([item(website_status=DONE[0])])["action"])

    def test_auto_publish_off_prepares_for_user(self):
        result = self.plan([queued()])
        self.assertEqual(("prepare", True), (result["action"], result["requires_user"]))
        self.assertEqual("wait_user", self.plan([queued(status="prepared")])["action"])

    def test_auto_publish_requires_current_rules_version(self):
        self.assertEqual("prepare", self.plan([queued()], prefs=dict(pipeline_auto_publish=True))["action"])
        result = self.plan([queued()], prefs=AUTO)
        self.assertEqual(("publish", False, "q"), (result["action"], result["requires_user"], result["item_id"]))

    def test_answer_is_handled_before_publication_at_any_balance(self):
        # a fulfilled answer is handled first (download), never a new publish
        self.assertEqual("download", self.plan([fulfilled(), queued()], dict(points=100), AUTO)["action"])
        self.assertEqual("download", self.plan([fulfilled(), queued()], dict(points=900), AUTO)["action"])

    def test_waiting_items_do_not_stop_publish(self):
        result = self.plan([waiting(), queued()], dict(points=100, last_sync_time=NOW.isoformat()), AUTO)
        self.assertEqual("publish", result["action"])

    def test_manual_decision_waits_for_user(self):
        result = self.plan([deciding()], prefs=dict(pipeline_auto_adopt=False))
        self.assertEqual(("wait_user", True), (result["action"], result["requires_user"]))
        self.assertEqual("wait_user", self.plan([deciding()], prefs=dict(pipeline_auto_adopt=True))["action"])  # no rules version

    def test_auto_adopt_only_on_full_match(self):
        self.assertEqual("adopt", self.plan([deciding()], prefs=AUTO)["action"])
        weak = deciding(verification=dict(MATCH, bibliography=dict(status="unverified")))
        self.assertEqual("wait_user", self.plan([weak], prefs=AUTO)["action"])
        review = deciding(verification=dict(MATCH, status="review"))
        self.assertEqual("wait_user", self.plan([review], prefs=AUTO)["action"])
        nobib = deciding(verification=dict(status="identity_match", sha256="x"))
        self.assertEqual("wait_user", self.plan([nobib], prefs=AUTO)["action"])
        tried = deciding(adopt_action=dict(status="attempted"))
        self.assertEqual("wait_user", self.plan([tried], prefs=AUTO)["action"])
        demo = dict(deciding(), source="demo")
        self.assertEqual("idle", self.plan([demo], prefs=AUTO)["action"])

    def test_auto_reject_takes_precedence(self):
        bad = deciding(doi_origin="user", verification=dict(status="conflict", primary_dois=["10.9999/other"], title_score=20, sha256="x"))
        prefs = dict(rejection_mode="auto", rejection_rules_version=REJECTION_RULES_VERSION)
        self.assertEqual("reject_auto", self.plan([bad], prefs=prefs)["action"])
        self.assertEqual("wait_user", self.plan([bad], prefs={})["action"])

    def test_download_picks_earliest(self):
        a, b = fulfilled("b1", created="2026-10-19T09:00:00"), fulfilled("a1", created="2026-10-19T08:00:00")
        self.assertEqual("a1", self.plan([a, b])["item_id"])


class FakeAgent:
    def __init__(self):
        self.busy, self.commands, self.calls = False, queue.Queue(), []

    def enqueue(self, action, item_id=None, credentials=None):
        self.calls.append((action, item_id))


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        self.accounts = Accounts(self.temp.name)
        self.agent = FakeAgent()

    def make(self):
        return Pipeline(self.store, self.accounts, self.agent, start=False)

    def test_mcp_scope_and_site_gate(self):
        pipeline = self.make()
        pipeline.publish_limiter = MagicMock()
        pipeline.publish_limiter.wait_seconds.return_value = 0
        self.store.update_preferences(oa_first=False, mcp_website_actions=True, mcp_actions_account="default")
        self.store.update_account("default", points=600)
        first = self.store.add("First", "10.1234/a", account_id="default")
        second = self.store.add("Second", "10.1234/b", account_id="default")
        self.store.update(first, request_confirmed=True, request_mcp_auto_publish=True, request_reward=10)
        self.store.update(second, request_confirmed=True, request_reward=10)
        self.assertEqual("publish", pipeline.tick_mcp_authorized(NOW)["action"])
        self.assertEqual([("publish", first)], self.agent.calls)
        self.agent.calls.clear()
        self.store.add("Answer", "10.1234/c", account_id="default", source="website", owned=True,
                       assist_url=URL, website_status="待确认")
        self.assertIsNone(pipeline.tick_mcp_authorized(NOW))
        self.assertEqual([], self.agent.calls)

    def test_oa_unavailable_is_not_final_failure(self):
        self.assertEqual("oa_unavailable", acquisition_state(queued(oa_check={"status": "not_oa"}, request_confirmed=False))["code"])
        self.assertEqual("blocked", acquisition_state(queued(oa_check={"status": "needs_human"}), {"blocked": True, "item_id": "prior"})["code"])
        self.assertEqual("closed_unverified", acquisition_state(item(website_status="已关闭"))["code"])

    def test_authorized_answer_is_not_starved_by_unrelated_answer(self):
        pipeline = self.make()
        self.store.update_preferences(mcp_website_actions=True, mcp_actions_account="default")
        self.store.update_account("default", points=600)
        self.store.add("Earlier unrelated", "10.1234/x", account_id="default", source="website", owned=True,
                       assist_url=URL, website_status=FULFILLED[0], created="2026-10-19T09:00:00")
        target = self.store.add("Authorized", "10.1234/y", account_id="default", source="website", owned=True,
                                assist_url=URL + "different", website_status=FULFILLED[0], request_confirmed=True,
                                request_mcp_auto_publish=True, created="2026-10-19T10:00:00")
        self.assertEqual("download", pipeline.tick_mcp_authorized(NOW)["action"])
        self.assertEqual([("download", target)], self.agent.calls)

    def test_mcp_waits_for_every_own_answer_and_ignores_other_accounts(self):
        pipeline = self.make()
        pipeline.publish_limiter = MagicMock()
        pipeline.publish_limiter.wait_seconds.return_value = 0
        self.store.update_preferences(oa_first=False, mcp_website_actions=True, mcp_actions_account="default")
        first = self.store.add("First answer", "10.1234/first", account_id="default", source="website", owned=True,
                               assist_url=URL + "first", website_status=FULFILLED[0])
        second = self.store.add("Second answer", "10.1234/second", account_id="default", source="website", owned=True,
                                assist_url=URL + "second", website_status=FULFILLED[0], status="attention",
                                download_failure={"kind": "timeout"})
        self.store.add("Another account's answer", "10.1234/other", account_id="other", source="website",
                       owned=True, assist_url=URL + "foreign", website_status=FULFILLED[0])
        target = self.store.add("Authorized", "10.1234/y", account_id="default", request_confirmed=True,
                                request_mcp_auto_publish=True, request_reward=10)
        for balance in (None, 499, 500, 900):
            self.store.update_account("default", points=balance, last_sync_time=NOW.isoformat())
            self.assertIsNone(pipeline.tick_mcp_authorized(NOW))
        self.store.update(first, adopt_action={"status": "confirmed"})
        self.assertIsNone(pipeline.tick_mcp_authorized(NOW))
        self.assertEqual([], self.agent.calls)
        self.store.update(second, status="rejected", rejected_at=NOW.isoformat())
        self.assertEqual("publish", pipeline.tick_mcp_authorized(NOW)["action"])
        self.assertEqual([("publish", target)], self.agent.calls)
        self.agent.calls.clear()
        self.store.update(target, source="website", owned=True, assist_url=URL + "new", website_status=WAITING[0])
        another = self.store.add("Another authorized request", "10.1234/z", request_confirmed=True,
                                 request_mcp_auto_publish=True, request_reward=10)
        self.store.update_account("default", points=None)
        self.assertEqual("publish", pipeline.tick_mcp_authorized(NOW)["action"])
        self.assertEqual([("publish", another)], self.agent.calls)

    def test_execute_rechecks_known_answer_before_enqueueing_publish(self):
        pipeline = self.make()
        self.store.update_preferences(oa_first=False, **AUTO)
        self.store.update_account("default", points=900, last_sync_time=NOW.isoformat())
        target = self.store.add("Authorized", "10.1234/ready", request_confirmed=True)
        planned = pipeline.plan(NOW, local=False)[3]
        self.assertEqual(("publish", target), (planned["action"], planned["item_id"]))
        self.store.add("Arrived after planning", "10.1234/late", "website", owned=True,
                       assist_url=URL + "late", website_status=FULFILLED[0])
        self.assertFalse(pipeline.execute(planned))
        self.assertEqual([], self.agent.calls)

    def test_enabled_resets_on_restart(self):
        pipeline = self.make()
        self.store.update_preferences(pipeline_enabled=True)
        self.assertTrue(pipeline.enabled())
        again = Pipeline(Store(self.temp.name), Accounts(self.temp.name), self.agent, start=False)
        self.assertFalse(again.enabled())
        self.assertFalse(Store(self.temp.name).snapshot()["preferences"]["pipeline_enabled"])

    def test_tick_only_when_enabled_idle_and_not_user_step(self):
        pipeline = self.make()
        self.store.add("Paper", "10.1/x", account_id="default", source="website", owned=True, assist_url=URL, website_status=FULFILLED[0])
        self.assertIsNone(pipeline.tick(NOW))
        self.store.update_preferences(pipeline_enabled=True)
        self.agent.busy = True
        self.assertIsNone(pipeline.tick(NOW))
        self.agent.busy = False
        self.agent.commands.put("x")
        self.assertIsNone(pipeline.tick(NOW))
        self.agent.commands.get()
        self.assertEqual("download", pipeline.tick(NOW)["action"])
        self.assertEqual([("download", self.store.snapshot()["items"][0]["id"])], self.agent.calls)

    def test_user_steps_are_never_executed(self):
        pipeline = self.make()
        self.store.add("Local", "10.1/y", account_id="default")
        self.store.update_preferences(pipeline_enabled=True)
        self.assertIsNone(pipeline.tick(NOW))   # prepare requires the user
        self.assertEqual([], self.agent.calls)

    def test_other_account_items_are_ignored(self):
        pipeline = self.make()
        self.store.add("Other", "10.1/z", account_id="someone-else", source="website", owned=True, assist_url=URL, website_status=FULFILLED[0])
        self.store.update_preferences(pipeline_enabled=True)
        self.assertIsNone(pipeline.tick(NOW))


class ArchiveAndActionTests(AgentHarness, unittest.TestCase):


    def test_confirmed_reject_archives_file_without_deleting(self):
        item_id = self.downloaded(manual_reject_reason="文件不一致：首页是另一篇", manual_reject_category="file_mismatch")
        self.agent.reject(item_id)
        after = self.store.get(item_id)
        self.assertEqual("", after["pdf"])
        self.assertIsNone(after["verification"])
        self.assertIsNone(after["reject_action"])
        self.assertEqual("rejected", after["status"])
        archived = after["rejected_files"][0]
        self.assertEqual("downloads/one.pdf", archived["pdf"])
        self.assertEqual(FILE, archived["download_file_url"])
        self.assertEqual("confirmed", archived["reject_action"]["status"])
        self.assertTrue((self.store.root / "downloads" / "one.pdf").is_file())
        self.assertEqual("submitted", stage_of(after))

    def test_next_download_does_not_overwrite_archived_file(self):
        item_id = self.downloaded(manual_reject_reason="文件不一致：首页是另一篇", manual_reject_category="file_mismatch")
        self.agent.reject(item_id)
        download = MagicMock()
        download.suggested_filename = "Original Name.pdf"
        download.save_as.side_effect = lambda path: Path(path).write_bytes(b"%PDF-1.4 second")
        self.agent.stop.clear()
        from unittest.mock import patch
        with patch("ablesci.website.agent_download.verify_with_metadata", return_value=dict(status="review", reason="x", sha256="y")):
            self.agent.save_download(item_id, download, "Paper", "10.1234/ok")
        self.assertEqual(Path("downloads/%s/answer-2/Original Name.pdf" % item_id), Path(self.store.get(item_id)["pdf"]))
        self.assertEqual(b"%PDF-1.4 fixture", (self.store.root / "downloads" / "one.pdf").read_bytes())

    def test_adopt_confirmed_and_uncertain_never_retry(self):
        item_id = self.downloaded()
        self.store.update(item_id, verification=dict(MATCH, sha256=hashlib.sha256(b"%PDF-1.4 fixture").hexdigest()))
        self.agent.adopt(item_id)
        self.assertEqual("confirmed", self.store.get(item_id)["adopt_action"]["status"])
        self.assertEqual("done", stage_of(self.store.get(item_id)))
        self.controls.click.assert_called_once()
        with self.assertRaises(ValueError):
            self.agent.adopt(item_id)
        self.controls.click.assert_called_once()

    def test_adopt_unconfirmed_is_uncertain(self):
        item_id = self.downloaded()
        self.store.update(item_id, verification=dict(MATCH, sha256=hashlib.sha256(b"%PDF-1.4 fixture").hexdigest()))
        self.card.get_by_text.return_value.first.wait_for.side_effect = Exception("timeout")
        with self.assertRaises(ValueError):
            self.agent.adopt(item_id)
        self.assertEqual("uncertain", self.store.get(item_id)["adopt_action"]["status"])
        self.assertEqual("attention", stage_of(self.store.get(item_id)))

    def test_adopt_requires_unchanged_file_and_unique_control(self):
        item_id = self.downloaded()
        self.store.update(item_id, verification=dict(MATCH, sha256="0" * 64))
        with self.assertRaises(ValueError):
            self.agent.adopt(item_id)
        self.store.update(item_id, verification=dict(MATCH, sha256=hashlib.sha256(b"%PDF-1.4 fixture").hexdigest()))
        self.controls.count.return_value = 2
        with self.assertRaises(ValueError):
            self.agent.adopt(item_id)
        self.controls.click.assert_not_called()
        self.assertIsNone(self.store.get(item_id).get("adopt_action"))

    def test_adopt_refused_for_wrong_stage(self):
        item_id = self.store.add("Waiting", "", source="website", account_id="default", owned=True, assist_url=URL, website_status=WAITING[0])
        with self.assertRaises(ValueError):
            self.agent.adopt(item_id)

    def test_publish_blocked_by_gate_does_not_touch_page(self):
        self.store.add("Answer", "", source="website", account_id="default", owned=True, assist_url=URL + "z", website_status=FULFILLED[0])
        item_id = self.store.add("New", "10.1234/new", account_id="default", metadata_ref=dict(title="New"))
        with self.assertRaises(ValueError):
            self.agent.publish(item_id)
        self.agent.goto.assert_not_called()
        self.page.goto.assert_not_called()
        self.assertIsNone(self.store.get(item_id).get("publish_action"))

    def test_publish_detects_answer_observed_while_checking_reference(self):
        self.store.update_account(account_id="default", points=900)
        item_id = self.store.add("New", "10.1234/new", account_id="default", metadata_ref=dict(title="New"))

        def verify(*_):
            self.store.add("Answer", "", source="website", account_id="default", owned=True,
                           assist_url=URL + "z", website_status=FULFILLED[0])
            return "New"

        with patch.object(self.agent, "require_verified_reference", side_effect=verify), self.assertRaisesRegex(ValueError, "已收到的应助"):
            self.agent.publish(item_id)
        self.agent.goto.assert_not_called()
        self.assertIsNone(self.store.get(item_id).get("publish_action"))

    def test_sync_reads_points_when_present(self):
        self.agent.sync(None)
        metrics = self.store.snapshot()["account_metrics"]["default"]
        self.assertEqual(640, metrics["points"])
        self.assertIn("last_sync_time", metrics)

    def test_sync_without_balance_keeps_points(self):
        self.store.update_account(account_id="default", points=77)
        self.body.inner_text.return_value = "没有余额信息"
        self.agent.sync(None)
        self.assertEqual(77, self.store.snapshot()["account_metrics"]["default"]["points"])

    def test_switch_account_disables_pipeline(self):
        self.store.update_preferences(pipeline_enabled=True)
        other = self.agent.accounts.add("Second")
        self.agent.switch_account(other)
        self.assertFalse(self.store.snapshot()["preferences"]["pipeline_enabled"])


class PipelineApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.server = make_server(0, self.temp.name, auto_screen=False)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        html = urlopen(self.base).read().decode()
        self.token = (self.server.store.root / ".token").read_text(encoding="utf-8")

    def tearDown(self):
        self.server.pipeline.close()
        self.server.shutdown()
        self.server.server_close()
        self.server.agent.commands.put(("close", None, None))
        self.server.agent.thread.join(timeout=2)
        self.thread.join()
        self.temp.cleanup()

    def post(self, route, payload=None):
        request = Request(self.base + "/api/" + route, json.dumps(payload or {}).encode(), method="POST",
                          headers={"Content-Type": "application/json", "Origin": self.base, "X-Demo-Token": self.token})
        return json.load(urlopen(request))

    def state(self):
        return json.load(urlopen(self.base + "/api/state"))

    def bad(self, route, payload):
        with self.assertRaises(HTTPError) as caught:
            self.post(route, payload)
        self.assertEqual(400, caught.exception.code)

    def test_state_has_stage_and_pipeline_shape(self):
        self.post("import", {"text": "10.1234/shape\tA local paper"})
        state = self.state()
        self.assertEqual("queued", state["items"][0]["stage"])
        pipe = state["pipeline"]
        self.assertEqual({"enabled", "auto_publish", "auto_adopt", "sync_minutes", "rules_version", "points", "tier", "gate",
                          "next_step", "last_tick", "oa_first", "oa_challenge_mode", "oa_running", "session", "core_key_configured", "batch_pending", "restart_notice"}, set(pipe))
        self.assertEqual((False, False, False, 10, PIPELINE_RULES_VERSION, None, "batch"),
                         (pipe["enabled"], pipe["auto_publish"], pipe["auto_adopt"], pipe["sync_minutes"], pipe["rules_version"], pipe["points"], pipe["tier"]))
        self.assertEqual({"blocked", "item_id", "reason"}, set(pipe["gate"]))
        self.assertEqual({"action", "item_id", "label", "requires_user", "reason"}, set(pipe["next_step"]))
        self.assertEqual("oa_fetch", pipe["next_step"]["action"])
        self.assertIn("workflow", state["items"][0])

    def test_state_holds_each_queued_request_at_high_balance(self):
        self.server.store.update_account("default", points=900)
        self.server.store.add("Other account", "10.1234/other", "website", account_id="other", owned=True,
                              assist_url=URL + "other", website_status=FULFILLED[0])
        target = self.server.store.add("Authorized", "10.1234/ready", request_confirmed=True)
        self.assertFalse(self.state()["pipeline"]["gate"]["blocked"])
        answer = self.server.store.add("Answer ready", "10.1234/answer", "website", owned=True,
                                       assist_url=URL + "answer", website_status=FULFILLED[0])
        state = self.state()
        self.assertEqual(("blocked", False, False), (state["pipeline"]["tier"], state["pipeline"]["batch_pending"], state["publish"]["batch_pending"]))
        self.assertEqual(answer, state["pipeline"]["gate"]["item_id"])
        queued = next(item for item in state["items"] if item["id"] == target)
        self.assertEqual(("blocked", answer), (queued["acquisition"]["code"], queued["acquisition"]["blocking_item_id"]))

    def test_validation(self):
        for payload in ({}, {"enabled": "yes"}, {"enabled": 1}, {"auto_publish": None}, {"sync_minutes": 4}, {"sync_minutes": 121},
                        {"sync_minutes": "10"}, {"sync_minutes": True}, {"sync_minutes": 10.0}, {"bogus": True}, {"rules_version": PIPELINE_RULES_VERSION}):
            self.bad("pipeline", payload)
        self.assertFalse(self.state()["pipeline"]["enabled"])

    def test_auto_modes_need_matching_rules_version(self):
        self.bad("pipeline", {"auto_publish": True})
        self.bad("pipeline", {"auto_adopt": True, "rules_version": "old"})
        self.post("pipeline", {"auto_publish": True, "rules_version": PIPELINE_RULES_VERSION})
        pipe = self.state()["pipeline"]
        self.assertEqual((True, False), (pipe["auto_publish"], pipe["auto_adopt"]))
        self.post("pipeline", {"auto_publish": False})
        self.assertFalse(self.state()["pipeline"]["auto_publish"])
        self.assertEqual("", self.server.store.snapshot()["preferences"]["pipeline_rules_version"])

    def test_enable_and_sync_interval(self):
        self.post("pipeline", {"enabled": True, "sync_minutes": 30})
        pipe = self.state()["pipeline"]
        self.assertEqual((True, 30), (pipe["enabled"], pipe["sync_minutes"]))

    def test_stale_rules_version_disables_effective_auto_mode(self):
        self.server.store.update_preferences(pipeline_auto_publish=True, pipeline_rules_version="old")
        self.assertFalse(self.state()["pipeline"]["auto_publish"])

    def test_step_endpoint_refuses_user_steps_and_runs_others(self):
        self.post("pipeline", {"oa_first": False})
        self.post("import", {"text": "10.1234/step\tA local paper"})
        self.bad("pipeline/step", {})
        self.server.store.add("Answer", "", source="website", account_id="default", owned=True, assist_url=URL, website_status=FULFILLED[0])
        calls = []
        self.server.agent.enqueue = lambda *a, **k: calls.append(a)
        result = self.post("pipeline/step", {})
        self.assertTrue(result["executed"])
        self.assertEqual("download", calls[0][0])

    def test_browser_adopt_and_publish_guards(self):
        self.post("import", {"text": "10.1234/guard\tA local paper"})
        local = self.state()["items"][0]["id"]
        calls = []
        self.server.agent.enqueue = lambda *a, **k: calls.append(a)
        self.bad("browser", {"action": "adopt", "id": local, "confirmed": True})           # wrong stage
        waiting_id = self.server.store.add("W", "", source="website", account_id="default", owned=True, assist_url=URL, website_status=WAITING[0])
        self.bad("browser", {"action": "publish", "id": waiting_id})                       # already published
        deciding_id = self.server.store.add("D", "10.1/d", source="website", account_id="default", owned=True, assist_url=URL + "d",
                                            website_status=FULFILLED[0], pdf="downloads/d.pdf", download_file_url=FILE, verification=dict(MATCH))
        self.bad("browser", {"action": "adopt", "id": deciding_id})                        # not confirmed
        self.bad("browser", {"action": "adopt", "id": deciding_id, "confirmed": "true"})
        self.assertEqual([], calls)
        self.post("browser", {"action": "adopt", "id": deciding_id, "confirmed": True})
        self.bad("browser", {"action": "publish", "id": local})                              # publish spends points: confirmation required
        self.bad("browser", {"action": "publish", "id": local, "confirmed": True})           # known answer still awaiting adoption
        self.server.store.update(deciding_id, adopt_action={"status": "confirmed"})
        self.post("browser", {"action": "publish", "id": local, "confirmed": True})
        self.assertEqual([("adopt", deciding_id, None), ("publish", local, None)], calls)

    def test_mcp_permission_still_required_for_new_actions(self):
        self.post("import", {"text": "10.1234/mcp\tA local paper"})
        local = self.state()["items"][0]["id"]
        self.bad("browser", {"action": "publish", "id": local, "mcp_call": True})

    def test_account_switch_disables_pipeline(self):
        self.post("pipeline", {"enabled": True})
        other = self.server.accounts.add("Second test account")
        self.server.agent.switch_account(other)
        self.assertFalse(self.state()["pipeline"]["enabled"])

    def test_state_reads_do_not_start_browser_work(self):
        self.state()
        self.assertTrue(self.server.agent.commands.empty())


if __name__ == "__main__":
    unittest.main()
