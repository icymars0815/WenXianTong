"""Offline regressions for authorization changes, storage failures and controlled recovery."""
import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from ablesci.cli import kytdl
from ablesci.cli.kytdl_client import Client
from ablesci.flow import intake, recovery, settings, tasks
from ablesci.flow.core import Store
from ablesci.flow.pipeline import Pipeline
from ablesci.server.app import make_server
from tests.helpers import PublishBase, El, FakeAgent, start, stop, add_batch
from tests.test_ai_takeover import takeover


class PermissionBoundary(PublishBase):
    def interrupt_tip(self, interrupt):
        self.store.update_preferences(**takeover(auto=10))
        iid = self.item(request_confirmed=True, request_reward=10, request_mcp_auto_publish=True,
                        request_auto_confirmed=True)
        self.agent._mcp_scope = dict(account_id="default", item_id=iid, generation=0, auto=True)
        self.script(response=None)
        direct = El("直接提交", on_click=lambda: setattr(self.page, "response", dict(code=0)))

        def interrupt_submit():
            interrupt()
            self.page.layers.append(El("快捷提示：确认直接提交？", buttons=[direct]))

        self.page.submit.on_click = interrupt_submit
        self.assertIsNotNone(self.run_publish(iid))
        self.assertEqual((1, 0), (self.page.submit.clicks, direct.clicks))
        self.assertEqual("uncertain", self.store.get(iid)["publish_action"]["status"])
        account = self.store.snapshot()["account_metrics"]["default"]
        self.assertEqual((0, 10), (settings.spent_today(account), settings.pending_today(account)))
        self.assertIsNotNone(self.run_publish(iid))
        self.assertEqual(1, self.page.submit.clicks)

    def test_off_after_form_submit(self):
        self.interrupt_tip(lambda: settings.change_authority(self.store, "default", dict(enabled=False)))

    def test_lowered_limit_after_form_submit(self):
        self.interrupt_tip(lambda: settings.change_authority(self.store, "default",
                                                           dict(enabled=True, confirmed=True, auto_confirm_max=0)))

    def test_stop_after_form_submit(self):
        self.interrupt_tip(self.agent.request_stop)

    def test_account_changed_after_form_submit(self):
        self.interrupt_tip(lambda: setattr(self.agent, "accounts", MagicMock(active_id="another")))

    def test_timeout_does_not_issue_second_decision_click(self):
        iid = self.item()
        control = MagicMock()

        def uncertain(**kwargs):
            self.assertEqual("attempted", self.store.get(iid)["adopt_action"]["status"])
            self.agent.request_stop()
            raise TimeoutError("unknown outcome")

        control.click.side_effect = uncertain
        with self.assertRaisesRegex(ValueError, "未确认"):
            self.agent.click_or_handover(iid, control, "采纳")
        self.assertEqual(1, control.click.call_count)
        self.assertEqual("uncertain", self.store.get(iid)["adopt_action"]["status"])


class LocalCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.server = start(self.tmp / "db", permission=True)
        self.addCleanup(stop, self.server)
        self.store, self.pipeline = self.server.store, self.server.pipeline
        self.server.agent.enqueue = MagicMock()
        self.client = Client(f"http://127.0.0.1:{self.server.server_port}", self.store.root / ".token")

    def cli(self, *args, code=0):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            status = kytdl.main([*args, "--json"], self.client)
        result = json.loads(out.getvalue())
        self.assertEqual(status, code, result.get("error"))
        return result

    def enable(self, limit=10, cap=200):
        self.cli("ai", "on", "--auto-max", str(limit), "--daily-cap", str(cap), "--confirmed")


class Confirmation(LocalCase):
    def test_single_preview_bound_to_paper_version_budget_and_price(self):
        self.enable(0)
        iid, = add_batch(self.server, 1)
        self.store.update(iid, status="attention", request_confirmed=True, request_reward=10,
                          publish_check=dict(kind="min_reward_raised", min_reward=20), publish_blocked=True)
        args = ("confirm", iid, "--reward", "20")
        before = self.store.snapshot()
        preview = self.cli(*args)
        self.assertEqual(before, self.store.snapshot())
        self.cli(*args, "--confirmed", code=1)
        self.cli(*args, "--confirmed", "--preview-id", "wrong", code=1)
        self.cli("confirm", iid, "--reward", "30", "--confirmed", "--preview-id", preview["preview_id"], code=1)
        self.assertEqual(before, self.store.snapshot())
        preview = self.cli(*args)
        self.store.update(iid, title="Changed fictional article", oa_check=dict(status="not_oa", version="acceptedVersion"))
        self.cli(*args, "--confirmed", "--preview-id", preview["preview_id"], code=1)
        preview = self.cli(*args)
        self.store.update_account(points=61)
        blocked = self.store.snapshot()
        self.cli(*args, "--confirmed", "--preview-id", preview["preview_id"], code=1)
        self.assertEqual(blocked, self.store.snapshot())
        self.store.update_account(points=500)
        preview = self.cli(*args)
        receipt = ("--confirmed", "--preview-id", preview["preview_id"])
        self.cli(*args, *receipt)
        after = self.store.get(iid)
        self.assertEqual((20, False, True), (after["request_reward"], after["publish_blocked"], after["request_confirmed"]))
        self.assertEqual(1, len(after["publish_history"]))
        self.cli(*args, *receipt, code=1)

    def test_revoke_between_selection_and_save(self):
        self.enable()
        iid, = add_batch(self.server, 1)
        original = intake.confirm

        def revoke(*args, **kwargs):
            self.enable(0)
            return original(*args, **kwargs)

        with patch.object(intake, "confirm", side_effect=revoke):
            self.assertEqual([], self.pipeline.ai_auto_confirm())
        self.assertFalse(self.store.get(iid).get("request_confirmed"))
        self.assertIsNone(self.pipeline.tick_mcp_authorized())

    def test_legacy_authority_off_and_same_second_reenable(self):
        self.enable()
        first, = add_batch(self.server, 1)
        self.assertEqual([first], self.pipeline.ai_auto_confirm())
        old = self.store.snapshot()["preferences"]["mcp_action_generation"]
        self.assertIn(first, self.cli("ai", "off")["paused"])
        self.assertFalse(self.store.snapshot()["preferences"]["mcp_website_actions"])
        self.assertGreater(self.store.snapshot()["preferences"]["mcp_action_generation"], old)
        self.assertIsNone(self.pipeline.tick_mcp_authorized())
        during, = add_batch(self.server, 1, "during")
        self.enable()
        last, = add_batch(self.server, 1, "next")
        self.assertEqual([last], self.pipeline.ai_auto_confirm())
        self.assertFalse(any(self.store.get(i).get("request_confirmed") for i in (first, during)))
        self.enable(0)
        self.assertIsNone(self.pipeline.tick_mcp_authorized())
        self.assertFalse(self.store.get(last)["request_confirmed"])

    def test_committed_and_pending_restrict_other_batches(self):
        self.enable(cap=30)
        settings.record_spend(self.store, "default", 10)
        self.store.mutate(lambda data: settings.reserve_spend(data, "default", "publish:prior", 10))
        a, b = add_batch(self.server, 2)
        c, = add_batch(self.server, 1, "more")
        self.assertEqual([a], self.pipeline.ai_auto_confirm())
        for iid in (b, c):
            self.assertFalse(self.store.get(iid)["request_confirmed"])
            self.assertEqual("daily_cap", self.store.get(iid)["confirmation_wait"]["kind"])
        notices = [r for r in self.cli("status")["needs_user"] if r["kind"].startswith("daily_cap")]
        notice, = notices
        self.assertEqual((10, 10, 10, 10, 40), tuple(notice[k] for k in
                         ("spent_today", "pending_today", "confirmed_unpublished", "next_points", "suggested_daily_cap")))
        self.assertEqual("kytdl ai on --daily-cap 40 --confirmed", notice["confirmation_command"])
        tomorrow = datetime.now().astimezone() + timedelta(days=1)
        self.assertEqual([b, c], self.pipeline.ai_auto_confirm(tomorrow))
        self.assertEqual([], self.pipeline.ai_auto_confirm(tomorrow))

    def test_reserve_leaves_room_for_only_one_request(self):
        self.enable()
        self.store.update_account(points=60)
        a, b = add_batch(self.server, 2)
        self.assertEqual([a], self.pipeline.ai_auto_confirm())
        self.assertEqual("reserve", self.store.get(b)["confirmation_wait"]["kind"])

    def test_disk_failure_does_not_reanimate_authority(self):
        self.enable(0)
        iid, = add_batch(self.server, 1)
        args = ("confirm", "B1", "--ids", iid)
        preview = self.cli(*args)
        with patch("ablesci.flow.core.write_json_durable", side_effect=OSError("simulated device failure")):
            self.cli(*args, "--preview-id", preview["preview_id"], "--confirmed", code=1)
        self.assertFalse(self.store.get(iid)["request_confirmed"])
        self.store.event("unrelated event")
        self.assertFalse(Store(self.store.root).get(iid)["request_confirmed"])
        self.assertTrue(self.store.action_block("default"))
        self.assertIsNone(self.pipeline.tick_mcp_authorized())
        self.server.agent.enqueue.assert_not_called()

    def test_broken_library_and_failed_create_leave_nothing_to_publish(self):
        self.enable()
        index = self.store.root / "literature" / "list.csv"
        index.parent.mkdir(exist_ok=True)
        index.write_text("unexpected,columns\n", encoding="utf-8")
        self.cli("get", "10.1234/fiction", "--no-wait", "--brief", code=1)
        index.unlink()
        with patch("ablesci.flow.core.write_json_durable", side_effect=OSError("simulated device failure")):
            with self.assertRaises(OSError):
                tasks.create(self.store, "default", dict(text="10.1234/fiction"))
        snapshot = self.store.snapshot()
        self.assertFalse(snapshot.get("tasks") or snapshot.get("batches") or snapshot.get("items"))
        self.assertEqual([], self.pipeline.ai_auto_confirm())
        self.server.agent.enqueue.assert_not_called()

    def test_restore_from_a_backup_older_than_the_settlement(self):
        from ablesci.flow import task_budget
        from tests.helpers import DETAIL

        self.enable()
        result = self.cli("get", "10.1234/settlement", "--brief", "--no-wait", "--budget", "20")
        tid = result["task_id"]
        iid, = self.store.snapshot()["tasks"][tid]["item_ids"]
        self.store.update(iid, oa_check=dict(status="not_oa"))
        intake.next_screening(self.store, True, self.server.notifier)
        self.assertEqual([iid], self.pipeline.ai_auto_confirm())
        before = self.store.file.read_bytes()
        self.server.agent.reserve_publication(iid, "default", 10, "", {}, 500)
        self.assertTrue(self.server.agent.complete_publication(iid, DETAIL, "default"))
        self.assertFalse(self.server.agent.complete_publication(iid, DETAIL, "default"))
        folder = self.tmp / "old_after_settlement"
        folder.mkdir()
        (folder / "queue.json.bak").write_bytes(before)
        (folder / "queue.actions.json").write_bytes(self.store.action_file.read_bytes())
        restored = Store(folder)
        data = restored.snapshot()
        self.assertTrue(restored.action_block("default"))
        self.assertEqual(DETAIL, restored.get(iid)["assist_url"])
        self.assertEqual("confirmed", restored.get(iid)["publish_action"]["status"])
        wallet = task_budget.ledger(data, data["tasks"][tid])
        self.assertEqual((10, 0), (wallet["spent"], wallet["pending"]))
        self.assertEqual(10, settings.spent_today(data["account_metrics"]["default"]))

    def test_storage_failure_between_reservation_and_write_has_no_live_click(self):
        from ablesci.flow import core
        self.enable()
        iid, = add_batch(self.server, 1)
        self.assertEqual([iid], self.pipeline.ai_auto_confirm())
        original = core.write_json_durable

        def fail_primary(path, state):
            if path == self.store.file:
                raise OSError("fixture out of space")
            return original(path, state)

        with patch.object(core, "write_json_durable", side_effect=fail_primary), self.assertRaises(OSError):
            self.server.agent.reserve_publication(iid, "default", 10, "5d", {}, 500)
        self.assertIsNone(self.store.get(iid).get("publish_action"))
        self.assertEqual(0, settings.pending_today(self.store.snapshot()["account_metrics"]["default"]))
        self.assertIsNone(self.pipeline.tick_mcp_authorized())
        self.server.agent.enqueue.assert_not_called()

    def test_expired_preview_and_old_manual_authority_require_an_explicit_new_preview(self):
        self.enable(0)
        iid, = add_batch(self.server, 1)
        args = ("confirm", "B1", "--ids", iid)
        tokens = self.server.mcp_api.tokens
        with patch.object(tokens, "clock", return_value=100):
            preview = self.cli(*args)
        with patch.object(tokens, "clock", return_value=101 + tokens.ttl):
            self.cli(*args, "--preview-id", preview["preview_id"], "--confirmed", code=1)
        preview = self.cli(*args)
        self.cli(*args, "--preview-id", preview["preview_id"], "--confirmed")
        self.cli("ai", "off")
        self.enable(0)
        self.assertTrue(self.store.get(iid)["resume_required"])
        self.assertIsNone(self.pipeline.tick_mcp_authorized())
        args = ("confirm", iid, "--reward", "10")
        preview = self.cli(*args)
        self.cli(*args, "--preview-id", preview["preview_id"], "--confirmed")
        self.assertFalse(self.store.get(iid)["resume_required"])

    def test_corrupt_or_missing_queue_holds_actions_even_after_restart(self):
        self.enable()
        iid, = add_batch(self.server, 1)
        self.pipeline.ai_auto_confirm()
        older = self.store.file.read_bytes()
        self.server.agent.reserve_publication(iid, "default", 10, "", {}, 500, original=self.store.get(iid))
        for case in ("corrupt", "missing", "legacy"):
            with self.subTest(case=case):
                folder = self.tmp / case
                folder.mkdir()
                if case != "missing":
                    (folder / "queue.json").write_bytes(b"{invalid")
                (folder / "queue.json.bak").write_bytes(older)
                if case != "legacy":
                    (folder / "queue.actions.json").write_bytes(self.store.action_file.read_bytes())
                store = Store(folder)
                self.assertTrue(store.action_block("default"))
                store = Store(folder)
                if case != "legacy":
                    self.assertEqual("uncertain", store.get(iid)["publish_action"]["status"])
                    self.assertEqual(10, recovery.review(store, "default")["pending"])
                else:
                    self.assertFalse(store.get(iid)["request_confirmed"])
                self.assertTrue(store.action_block("default"))
                pipe = Pipeline(store, self.server.accounts, FakeAgent(), start=False)
                self.assertIsNone(pipe.tick_mcp_authorized())
                with self.assertRaises(ValueError):
                    recovery.review(store, "default", confirmed=True)
                store.update_account(recovery_sync=store.snapshot()["recovery"]["id"])
                self.assertFalse(recovery.review(store, "default", confirmed=True)["paused"])
                self.assertTrue(store.action_block("another"))
                self.assertIsNone(pipe.tick_mcp_authorized())


class Lifetime(unittest.TestCase):
    def test_no_scheduled_work_after_server_close(self):
        with tempfile.TemporaryDirectory() as folder:
            server = make_server(0, folder, start_monitor=True, auto_screen=False)
            server.server_close()
            server.pipeline.woken.set()
            for worker in (server.pipeline.thread, server.monitor.thread, server.agent.thread, server.agent.worker.thread):
                self.assertFalse(worker.is_alive())
            server.server_close()
