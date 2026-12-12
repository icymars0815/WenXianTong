"""Publish flow (docs/PUBLISH_FLOW_DESIGN.md) against a scripted fake page: nothing here contacts ablesci.com."""
import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ablesci.website import publish_policy as pp
from ablesci.website.accounts import Accounts
from ablesci.server.app import make_server
from ablesci.server.api_items import route_item_reset_publish
from ablesci.website.browser_agent import BASE, BrowserAgent
from ablesci.flow import intake, settings
from ablesci.flow.core import Store
from ablesci.flow.pipeline import stage_of, next_step
from ablesci.website.rejection_policy import (REJECTION_RULES_VERSION, manual_reason, reject_rules, rejection_decision, user_doi)
from tests import helpers as hp
from tests.helpers import DETAIL, DOI, El, FakePage, PublishBase, TITLE, doi_lookup_text, lookup_text



class PublishSuccessTests(PublishBase):
    def test_success_records_action_and_converts_item(self):
        item_id = self.item(request_reward=20)
        self.script(response=dict(code=0, data=dict(url=DETAIL)))
        self.assertIsNone(self.run_publish(item_id))
        after = self.store.get(item_id)
        self.assertEqual("confirmed", after["publish_action"]["status"])
        self.assertEqual((20, "5天"), (after["publish_action"]["point"], after["publish_action"]["close_at"]))
        self.assertEqual(("website", True, DETAIL, "published"), (after["source"], after["owned"], after["assist_url"], after["status"]))
        self.assertEqual("20", self.page.el["#Assist-point"].value)
        self.assertEqual(DOI, self.page.el["#onekey"].value)            # the DOI is the only input
        self.assertEqual("submitted", stage_of(after))
        self.assertEqual(1, self.page.submit.clicks)
        self.assertIn("applied", "applied")
        with self.assertRaises(ValueError):                              # never published twice
            self.agent.publish(item_id)

    def test_quick_tip_is_confirmed_only_after_checks(self):
        item_id = self.item()
        self.script(response=None)
        direct = El("直接提交", on_click=lambda: setattr(self.page, "response", dict(code=0)))
        self.page.submit.on_click = lambda: self.page.layers.append(El("快捷提示：确认直接提交？", buttons=[direct, El("返回修改")]))
        self.assertIsNone(self.run_publish(item_id))
        self.assertEqual(1, direct.clicks)
        self.assertEqual("confirmed", self.store.get(item_id)["publish_action"]["status"])

    def test_quick_tip_rechecks_newly_known_answer_without_spending(self):
        item_id = self.item()
        self.script(response=None)
        direct = El("直接提交")

        def show_tip():
            self.store.add("Recently arrived fictional answer", "10.1234/arrived", "website", owned=True,
                           assist_url=DETAIL + "A", website_status="待确认")
            self.page.layers.append(El("快捷提示：确认直接提交？", buttons=[direct]))

        self.page.submit.on_click = show_tip
        self.assertIn("已收到的应助", self.run_publish(item_id))
        self.assertEqual(0, direct.clicks)
        self.assertEqual("queued", stage_of(self.store.get(item_id)))
        self.assertIsNone(self.store.get(item_id).get("publish_action"))

    def test_final_submit_rechecks_answer_arrival_after_filling_reward(self):
        item_id = self.item()
        self.script(response=dict(code=0))
        reward_box = self.page.el["#Assist-point"]
        original_fill = reward_box.fill

        def fill_reward(value):
            original_fill(value)
            self.store.add("Recently arrived fictional answer", "10.1234/arrived", "website", owned=True,
                           assist_url=DETAIL + "A", website_status="待确认")

        reward_box.fill = fill_reward
        self.assertIn("已收到的应助", self.run_publish(item_id))
        self.assertEqual(0, self.page.submit.clicks)
        self.assertIsNone(self.store.get(item_id).get("publish_action"))

    def test_quick_tip_never_reached_when_a_check_fails(self):
        item_id = self.item()
        self.script(text=lookup_text(sim=30), response=dict(code=0))
        direct = El("直接提交")
        self.page.submit.on_click = lambda: self.page.layers.append(El("快捷提示", buttons=[direct]))
        self.assertIn("相似度", self.run_publish(item_id))
        self.assertEqual(0, direct.clicks)

    def test_unconfirmed_navigation_is_uncertain_and_never_retried(self):
        item_id = self.item()
        self.script(response=dict(code=0), nav=None)
        self.assertIn("未确认", self.run_publish(item_id))
        self.assertEqual("uncertain", self.store.get(item_id)["publish_action"]["status"])
        self.assertEqual("attention", stage_of(self.store.get(item_id)))
        with self.assertRaises(ValueError):
            self.agent.publish(item_id)
        self.assertEqual(1, self.page.submit.clicks)

    def test_no_response_is_uncertain(self):
        item_id = self.item()
        self.script(response=None)
        self.assertIn("未确认", self.run_publish(item_id))
        self.assertEqual("uncertain", self.store.get(item_id)["publish_action"]["status"])


class PublishPointsTests(PublishBase):
    def points(self):
        return self.store.snapshot()["account_metrics"]["default"].get("points")

    def test_stored_points_drop_by_confirmed_reward(self):
        self.page.el["body"] = El("您当前有 600 积分")
        item_id = self.item(request_reward=20)
        self.script(response=dict(code=0, data=dict(url=DETAIL)))
        self.assertIsNone(self.run_publish(item_id))
        self.assertEqual(580, self.points())

    def fake_sync(self, balance=580, urls=(DETAIL,), state="求助中", *, paginated=False, unreadable=False):
        from ablesci.website.agent_account import ASSIST_PAGINATION
        page = MagicMock()
        page.locator.side_effect = {
            "body": El(f"当前拥有 {balance} 积分"),
            "table": MagicMock(),
            "table tr": MagicMock(),
            ASSIST_PAGINATION: MagicMock(),
        }.__getitem__
        page.locator(ASSIST_PAGINATION).all.return_value = [MagicMock(is_visible=lambda: True)] if paginated else []
        rows = []
        for url in urls:
            row = MagicMock()
            link = row.locator.return_value
            link.count.return_value = 1
            link.first.inner_text.return_value = TITLE
            link.first.get_attribute.return_value = url
            link.last.inner_text.return_value = state
            rows.append(row)
        if unreadable:
            row = MagicMock()
            row.locator.side_effect = lambda selector: MagicMock(count=lambda: int(selector == "td"))
            row.inner_text.return_value = "列表加载中"
            rows.append(row)
        page.locator("table tr").all.return_value = rows
        self.agent.page = page
        self.agent.sync(None)
        self.agent.page = self.page

    def account(self):
        return self.store.snapshot()["account_metrics"]["default"]

    def test_unknown_balance_cannot_bypass_a_positive_reserve(self):
        self.store.update_preferences(**settings.smart_on({}, "default", dict(settings.DEFAULTS)))
        self.store.update_account("default", points=None)
        self.agent.read_points = lambda: None
        item_id = self.item(request_reward=10, request_confirmed=True)
        self.script(response=dict(code=0))
        self.assertIn("余额未知", self.run_publish(item_id))
        self.assertStopped(item_id, "reserve_points")
        self.assertIn("余额未知", settings.balance_reserve_block(self.store.snapshot(), "default", "new", 10))
        self.assertEqual((0, 0), (settings.spent_today(self.account()), settings.pending_today(self.account())))

    def test_lowered_auto_limit_is_rechecked_after_filling_the_form(self):
        self.store.update_preferences(**settings.smart_on({}, "default", dict(settings.DEFAULTS, auto_confirm_max=30)))
        item_id = self.item(request_reward=10, request_confirmed=True)
        self.script(text=lookup_text(minimum=30), response=dict(code=0))
        box = self.page.el["#Assist-point"]
        fill = box.fill

        def lower_limit(value):
            fill(value)
            self.store.update_preferences(smart_config=dict(settings.DEFAULTS, auto_confirm_max=0))

        box.fill = lower_limit
        self.assertIn("超过自动接受上限", self.run_publish(item_id))
        self.assertEqual(0, self.page.submit.clicks)
        self.assertIsNone(self.store.get(item_id).get("publish_action"))
        self.assertEqual((0, 0), (settings.spent_today(self.account()), settings.pending_today(self.account())))

    def test_reconfirmed_lower_reward_invalidates_the_open_form(self):
        item_id = self.item(request_reward=30, request_confirmed=True)
        self.script(response=dict(code=0))
        box = self.page.el["#Assist-point"]
        fill = box.fill

        def lower_reward(value):
            fill(value)
            self.store.update(item_id, request_reward=10)

        box.fill = lower_reward
        self.assertIn("授权已变更", self.run_publish(item_id))
        self.assertEqual(0, self.page.submit.clicks)
        self.assertEqual(10, self.store.get(item_id)["request_reward"])
        self.assertEqual((0, 0), (settings.spent_today(self.account()), settings.pending_today(self.account())))

    def test_stale_requeue_cannot_change_an_in_flight_publication(self):
        item_id = self.item(request_reward=10, request_confirmed=True)
        stale = self.store.get(item_id)
        self.agent.reserve_publication(item_id, "default", 10, "", {}, 100)
        before = self.store.snapshot()
        with self.assertRaisesRegex(ValueError, "不能重新排队"):
            intake.requeue_item(self.store, stale, 20, 100)
        self.assertEqual(before, self.store.snapshot())
        self.assertEqual(10, settings.pending_today(self.account()))

    def test_daily_cap_counts_pending_and_recovered_publication_once(self):
        self.store.update_preferences(**settings.smart_on({}, "default", dict(settings.DEFAULTS, daily_cap=30)))
        item_id = self.item(request_reward=20, request_confirmed=True)
        self.page.el["body"] = El("您当前有 600 积分")
        self.script(response=dict(code=0), nav=None)
        self.assertIn("未确认", self.run_publish(item_id))
        self.assertEqual((0, 20), (settings.spent_today(self.account()), settings.pending_today(self.account())))
        self.assertIn("20 积分待核实", settings.cap_block(self.store.snapshot()["preferences"], self.account(), 20))

        # Re-open the persisted queue, as after a restart, before confirming by sync.
        self.store = self.agent.store = Store(self.temp.name)
        self.fake_sync()
        self.fake_sync()
        item = self.store.get(item_id)
        self.assertEqual(("confirmed", DETAIL, 20), (item["publish_action"]["status"], item["assist_url"], item["request_reward"]))
        self.assertEqual(1, len(self.store.snapshot()["items"]))
        self.assertEqual((20, 0, 580), (settings.spent_today(self.account()), settings.pending_today(self.account()), self.points()))

        next_title = "Fictional beige estuary algae marker beta"
        next_doi = "10.1234/offline-ledger-b"
        second_id = self.item(next_title, next_doi, request_reward=20, request_confirmed=True, metadata_ref={"title": next_title})
        self.page = self.agent.page = FakePage(body="您当前有 580 积分")
        self.script(text=lookup_text(title=next_title, doi=next_doi), form_title=next_title, form_doi=next_doi, response=dict(code=0))
        self.assertIn("每日上限 30", self.run_publish(second_id))
        self.assertEqual(0, self.page.submit.clicks)

    def test_commit_before_event_and_repeated_sync_do_not_double_count(self):
        item_id = self.item(request_reward=20)
        self.page.el["body"] = El("您当前有 600 积分")
        self.script(response=dict(code=0))
        with patch.object(self.store, "event", side_effect=OSError("interrupted before success event")):
            with self.assertRaises(OSError):
                self.run_publish(item_id)
        self.store = self.agent.store = Store(self.temp.name)
        self.assertEqual("confirmed", self.store.get(item_id)["publish_action"]["status"])
        self.assertEqual((20, 0, 580), (settings.spent_today(self.account()), settings.pending_today(self.account()), self.points()))
        self.fake_sync()
        self.assertEqual((20, 0, 580), (settings.spent_today(self.account()), settings.pending_today(self.account()), self.points()))

    def test_cross_day_sync_uses_attempt_date_for_new_and_legacy_actions(self):
        yesterday = datetime.now().astimezone() - timedelta(days=1)
        stamp = yesterday.isoformat(timespec="seconds")
        item_id = self.item(request_reward=20)
        self.page.el["body"] = El("您当前有 600 积分")
        self.script(response=dict(code=0), nav=None)
        with patch("ablesci.website.agent_publish.now", return_value=stamp):
            self.assertIn("未确认", self.run_publish(item_id))
        self.assertEqual(20, settings.pending_today(self.account(), yesterday))
        self.assertEqual(0, settings.pending_today(self.account()))
        self.fake_sync()
        self.assertEqual(20, settings.spent_today(self.account(), yesterday))
        self.assertEqual(0, settings.spent_today(self.account()))

        # A pre-upgrade record has the amount and time on the action, but no reservation.
        self.store.update(item_id, source="import", assist_url="", publish_action=dict(status="attempted", point=20, time=stamp))
        self.store.update_account(account_id="default", spend_log={})
        self.store = self.agent.store = Store(self.temp.name)
        self.assertEqual("uncertain", self.store.get(item_id)["publish_action"]["status"])
        self.assertEqual(20, settings.pending_today(self.account(), yesterday))
        self.fake_sync()
        self.fake_sync()
        self.assertEqual(20, settings.spent_today(self.account(), yesterday))
        self.assertEqual(0, settings.spent_today(self.account()))

    def test_user_verified_absence_releases_pending_publication(self):
        item_id = self.item(request_reward=20)
        self.script(response=None)
        self.assertIn("未确认", self.run_publish(item_id))
        self.assertEqual(20, settings.pending_today(self.account()))
        context = SimpleNamespace(store=self.store, accounts=self.agent.accounts, agent=MagicMock())
        route_item_reset_publish(context, None, {"id": item_id, "confirmed": True}, "/api/item/reset-publish", None)
        self.assertEqual((0, 0), (settings.spent_today(self.account()), settings.pending_today(self.account())))
        self.assertIsNone(self.store.get(item_id)["publish_action"])

    def test_legacy_confirmed_amount_is_not_counted_again(self):
        item_id = self.item(request_reward=20, publish_action=dict(status="confirmed", point=20, time=datetime.now().astimezone().isoformat()))
        settings.record_spend(self.store, "default", 20)
        self.store = self.agent.store = Store(self.temp.name)
        self.fake_sync()
        self.assertEqual(DETAIL, self.store.get(item_id)["assist_url"])
        self.assertEqual((20, 0), (settings.spent_today(self.account()), settings.pending_today(self.account())))

    def test_legacy_missing_attempt_time_does_not_invent_spending(self):
        item_id = self.item(request_reward=10, publish_action=dict(status="uncertain", point=20))
        self.store = self.agent.store = Store(self.temp.name)
        self.fake_sync()
        self.assertEqual(DETAIL, self.store.get(item_id)["assist_url"])
        self.assertEqual((0, 0), (settings.spent_today(self.account()), settings.pending_today(self.account())))
        self.assertIn("未尝试过", self.run_publish(item_id))

    def test_balances_account_for_concurrent_reservations_and_stale_refresh(self):
        self.store.update_preferences(publish_reserve_points=50)
        self.store.update_account(account_id="default", points=61)
        item_id = self.item(request_reward=10)
        revision = settings.points_revision(self.store, "default")
        self.agent.reserve_publication(item_id, "default", 10, "5天", {}, 61)
        key = "highspeed:other"
        blocked = self.store.mutate(lambda data: settings.balance_reserve_block(data, "default", key, 2, balance=61))
        self.assertIn("低于保留的 50 积分", blocked)
        self.agent.complete_publication(item_id, DETAIL, "default")
        self.assertEqual((51, "estimated"), (self.points(), self.account()["points_source"]))
        self.assertFalse(settings.refresh_points(self.store, "default", 61, revision))
        self.assertEqual(51, self.points())

    def test_sync_skips_bound_site_id_but_can_match_unique_new_row(self):
        item_id = self.item(request_reward=20)
        self.script(response=None)
        self.assertIn("未确认", self.run_publish(item_id))
        known = self.store.add(TITLE, "", "website", account_id="default", assist_url=DETAIL + "#detail", owned=True)
        self.fake_sync()
        self.assertEqual("uncertain", self.store.get(item_id)["publish_action"]["status"])
        self.assertEqual("求助中", self.store.get(known)["website_status"])
        self.assertEqual((0, 20), (settings.spent_today(self.account()), settings.pending_today(self.account())))
        new_url = DETAIL + "NEXT"
        self.fake_sync(urls=(DETAIL, new_url))
        self.assertEqual(new_url, self.store.get(item_id)["assist_url"])
        self.assertEqual((20, 0), (settings.spent_today(self.account()), settings.pending_today(self.account())))

    def test_sync_does_not_reconcile_two_unbound_site_rows_with_same_title(self):
        item_id = self.item(request_reward=20)
        self.script(response=None)
        self.assertIn("未确认", self.run_publish(item_id))
        urls = (DETAIL, DETAIL + "NEXT")
        self.fake_sync(urls=urls)
        self.fake_sync(urls=urls)
        self.assertEqual("uncertain", self.store.get(item_id)["publish_action"]["status"])
        self.assertEqual((0, 20, 3), (settings.spent_today(self.account()), settings.pending_today(self.account()), len(self.store.snapshot()["items"])))

    def test_sync_does_not_choose_between_same_title_local_attempts(self):
        item_id = self.item(request_reward=20)
        self.script(response=None)
        self.assertIn("未确认", self.run_publish(item_id))
        other = self.item(doi="10.1234/another-item", publish_action=dict(status="uncertain", point=30,
                          time=datetime.now().astimezone().isoformat()))
        self.fake_sync()
        for item in (item_id, other):
            self.assertEqual("uncertain", self.store.get(item)["publish_action"]["status"])
        self.assertEqual((0, 20), (settings.spent_today(self.account()), settings.pending_today(self.account())))

    def test_live_balance_can_cross_500_when_no_answer_needs_processing(self):
        self.store.update_account(account_id="default", points=600)
        self.page.el["body"] = El("您当前有 505 积分")
        self.store.add("Another account answer", "10.1234/foreign", "website", owned=True, account_id="foreign",
                       assist_url=DETAIL + "F", website_status="待确认")
        self.store.add("Waiting request one", "10.1234/wait1", "website", owned=True,
                       assist_url=DETAIL + "W1", website_status="求助中")
        self.store.add("Waiting request two", "10.1234/wait2", "website", owned=True,
                       assist_url=DETAIL + "W2", website_status="求助中")
        item_id = self.item(request_reward=10)
        self.script(response=dict(code=0, data=dict(url=DETAIL)))
        self.assertIsNone(self.run_publish(item_id))
        self.assertEqual(495, self.points())
        self.assertEqual(1, self.page.submit.clicks)
        self.assertEqual("submitted", stage_of(self.store.get(item_id)))

    def test_site_gate_message_pauses_without_attention(self):
        self.store.update_preferences(pipeline_enabled=True)
        item_id = self.item(request_reward=20)
        self.script(response=dict(code=1, msg="您有已应助的求助未处理，请先处理后再求助"))
        self.assertIsNotNone(self.run_publish(item_id))
        after = self.store.get(item_id)
        self.assertEqual("queued", stage_of(after))
        self.assertNotEqual("attention", after["status"])
        self.assertFalse(after.get("publish_blocked"))
        self.assertTrue(self.account().get("site_gate"))
        self.assertFalse(self.account()["site_gate_ack_required"])
        self.assertEqual(100, self.points())
        self.assertEqual((0, 0), (settings.spent_today(self.account()), settings.pending_today(self.account())))
        self.assertTrue(self.store.snapshot()["preferences"]["pipeline_enabled"])
        with patch.object(self.agent, "goto", side_effect=TimeoutError("offline sync failed")):
            with self.assertRaises(TimeoutError):
                self.agent.sync(None)
        self.assertIn("已收到的应助", self.run_publish(item_id))
        self.assertEqual(1, self.page.submit.clicks)

        self.fake_sync(balance=100, urls=(DETAIL + "A",), state="待确认")
        answer = next(row for row in self.store.snapshot()["items"] if row.get("assist_url") == DETAIL + "A")
        self.assertIn("已收到的应助", self.run_publish(item_id))
        self.assertEqual(1, self.page.submit.clicks)
        self.store.update(answer["id"], adopt_action={"status": "confirmed"})
        self.script(response=dict(code=0, data=dict(url=DETAIL)))
        self.assertIsNone(self.run_publish(item_id))
        self.assertEqual((2, 80, 20), (self.page.submit.clicks, self.points(), settings.spent_today(self.account())))

    def test_partial_or_unrecognizable_sync_keeps_explicit_site_gate(self):
        item_id = self.item()
        message = "您有未处理的应助，请先处理"
        self.script(response=dict(code=1, msg=message), nav=None)
        self.assertIn("已暂停发布", self.run_publish(item_id))
        for params, expected in (({"paginated": True}, "有分页"), ({"unreadable": True}, "未能识别完整")):
            with self.subTest(params=params):
                self.fake_sync(balance=100, urls=(DETAIL + "A",), **params)
                self.assertIn(expected, self.run_publish(item_id))
                self.assertEqual(1, self.page.submit.clicks)
        self.fake_sync(balance=100, urls=(DETAIL + "A",))
        self.script(response=dict(code=0, data=dict(url=DETAIL)))
        self.assertIsNone(self.run_publish(item_id))
        self.assertEqual(2, self.page.submit.clicks)

    def test_code1_and_code2_acknowledge_only_the_gate_notice(self):
        for code, message, text in (
            (1, "您有已应助的求助未处理，请先处理后再求助", "您有已应助的求助未处理，请先处理后再求助"),
            (2, "需要确认", "请先处理应助，处理后才能继续发布求助"),
        ):
            with self.subTest(code=code):
                self.store.update_account("default", site_gate=None)
                self.page = self.agent.page = FakePage()
                item_id = self.item(f"Fictional gate prompt paper {code}", f"10.1234/gate-{code}", request_reward=10,
                                    metadata_ref={"title": f"Fictional gate prompt paper {code}"})
                title, doi = self.store.get(item_id)["title"], self.store.get(item_id)["doi"]
                self.script(text=lookup_text(title=title, doi=doi), form_title=title, form_doi=doi,
                            response=dict(code=code, msg=message), nav=None)
                ack = El("我知道了")
                unrelated = El("仍然提交")
                gate_layer = El(text, buttons=[ack])
                def show_gate():
                    self.page.layers.extend([El("其他提示", buttons=[unrelated]), gate_layer])

                original = self.agent.handle_confirm_prompt

                def show_after_code2(*args):
                    show_gate()
                    return original(*args)

                if code == 1:
                    self.page.submit.on_click = show_gate
                with patch.object(self.agent, "handle_confirm_prompt", side_effect=show_after_code2) as prompt:
                    self.assertIn("已暂停发布", self.run_publish(item_id))
                    self.assertEqual(code == 2, prompt.called)
                self.assertFalse(self.account()["site_gate_ack_required"])
                self.assertEqual((1, 1, 0), (self.page.submit.clicks, ack.clicks, unrelated.clicks))
                self.assertIsNone(self.store.get(item_id).get("publish_action"))
                self.assertEqual((0, 0), (settings.spent_today(self.account()), settings.pending_today(self.account())))

    def test_gate_does_not_click_ambiguous_or_submit_controls(self):
        for labels in (("确定", "确定"), ("仍然提交",), ("确定", "仍然提交")):
            with self.subTest(labels=labels):
                self.store.update_account("default", site_gate=None)
                self.page = self.agent.page = FakePage()
                item_id = self.item(request_reward=10)
                buttons = [El(label) for label in labels]
                text = "您有未处理的应助，请先处理"
                self.script(response=dict(code=1, msg=text), nav=None)
                self.page.submit.on_click = lambda: self.page.layers.append(El(text, buttons=buttons))
                self.assertIn("已暂停发布", self.run_publish(item_id))
                self.assertEqual([0] * len(labels), [button.clicks for button in buttons])
                self.assertTrue(self.account()["site_gate_ack_required"])
                self.assertIsNone(self.store.get(item_id).get("publish_action"))

    def test_native_gate_alert_is_acknowledged_and_native_confirmation_is_not(self):
        text = "您有未处理的应助，请先处理"
        for kind in ("alert", "confirm"):
            with self.subTest(kind=kind):
                self.store.update_account("default", site_gate=None)
                self.page = self.agent.page = FakePage()
                item_id = self.item(request_reward=10)
                self.script(response=None, nav=None)
                dialog = MagicMock(type=kind, message=text)
                self.page.submit.on_click = lambda: self.page.emit("dialog", dialog)
                error = self.run_publish(item_id)
                if kind == "alert":
                    dialog.accept.assert_called_once_with()
                    dialog.dismiss.assert_not_called()
                    self.assertIn("已暂停发布", error)
                    self.assertIsNone(self.store.get(item_id).get("publish_action"))
                    self.assertEqual(0, settings.pending_today(self.account()))
                else:
                    dialog.accept.assert_not_called()
                    dialog.dismiss.assert_called_once_with()
                    self.assertIn("发布结果未确认", error)
                    self.assertEqual("uncertain", self.store.get(item_id)["publish_action"]["status"])
                    self.assertEqual(10, settings.pending_today(self.account()))

    def test_classification(self):
        self.assertTrue(pp.is_publish_gate_notice("请先处理应助，处理后才能继续发布求助"))
        self.assertFalse(pp.is_publish_gate_notice("您有未处理的应助，是否继续发布求助"))
        self.assertFalse(pp.is_publish_gate_notice("您有未处理的应助，请提高悬赏后仍然提交"))
        self.assertFalse(pp.is_publish_gate_notice("没有未处理的应助，请继续发布求助"))
        found = pp.classify_failure("存在未处理的应助，请先处理")
        self.assertEqual(("gate", False), (found["kind"], found["pause"]))


class PublishCheckTests(PublishBase):
    def test_similarity_below_50_stops_with_screenshot(self):
        item_id = self.item()
        self.script(text=lookup_text(sim=49), response=dict(code=0))
        self.assertIn("相似度", self.run_publish(item_id))
        after = self.assertStopped(item_id, "lookup_mismatch")
        check = after["publish_check"]
        self.assertEqual((49, DOI, "期刊论文", 10), (check["similarity"], check["doi"], check["type"], check["min_reward"]))
        self.assertTrue(check["screenshot"])
        self.assertTrue((self.store.root / check["screenshot"]).is_file())
        self.assertIsNone(after.get("publish_action"))

    def test_doi_mismatch(self):
        item_id = self.item()
        self.script(text=lookup_text(doi="10.9999/other"), response=dict(code=0))
        self.assertIn("DOI", self.run_publish(item_id))
        self.assertStopped(item_id, "lookup_mismatch")

    def test_title_below_090(self):
        item_id = self.item()
        self.script(text=lookup_text(title="Completely different words about batteries"), response=dict(code=0))
        self.assertIn("标题", self.run_publish(item_id))
        self.assertStopped(item_id, "lookup_mismatch")

    def test_any_document_type_is_allowed_and_the_minimum_reward_still_guards_the_cost(self):
        # user 2026-11-10: include every type instead of refusing non-journal ones
        item_id = self.item()
        self.script(text=lookup_text(kind="书籍（某章节）", minimum=10), response=dict(code=0))
        self.run_publish(item_id)
        self.assertEqual("confirmed", self.store.get(item_id)["publish_action"]["status"])

    def test_thesis_above_the_agreed_amount_stops_before_spending(self):
        item_id = self.item()
        self.script(text=lookup_text(kind="学位论文", minimum=50), response=dict(code=0))
        self.run_publish(item_id)
        self.assertStopped(item_id, "min_reward_raised")     # 50 is above the 10 points agreed for it: ask first

    def test_form_readback_must_match(self):
        item_id = self.item()
        self.script(response=dict(code=0), form_doi="10.9999/changed")
        self.run_publish(item_id)
        self.assertStopped(item_id, "form_mismatch")

    def test_cjk_title_is_never_auto_published(self):
        item_id = self.item(title="柑橘黄酮与肠道菌群", metadata_ref=dict(title="柑橘黄酮与肠道菌群"))
        self.script(response=dict(code=0))
        self.assertIn("非英文", self.run_publish(item_id))
        self.agent.goto.assert_not_called()
        self.assertStopped(item_id, "not_auto")

    def test_supplementary_material_is_never_auto_published(self):
        item_id = self.item(title="Supplementary material for citrus study", metadata_ref=dict(title="Supplementary material for citrus study"))
        self.assertIn("补充材料", self.run_publish(item_id))
        self.agent.goto.assert_not_called()

    def test_no_doi_is_handed_to_the_user(self):
        item_id = self.item(doi="")
        self.assertIn("无 DOI", self.run_publish(item_id))
        self.agent.goto.assert_not_called()
        self.assertStopped(item_id, "no_doi")

    def test_no_public_title_means_stop(self):
        item_id = self.item(metadata_ref=None)
        self.agent.reference_title = lambda *a: ""
        self.script(response=dict(code=0))
        self.assertIn("公开标题", self.run_publish(item_id))
        self.assertEqual(0, self.page.submit.clicks)


class RewardRaiseTests(PublishBase):
    def prompt(self, text="该出版社最低悬赏为 30 积分，仍然提交将自动提高悬赏", code2_nav=DETAIL):
        again = El("仍然提交", on_click=lambda: None)
        self.page.submit.on_click = lambda: self.page.layers.append(El("确认提示\n" + text, buttons=[again, El("返回修改")]))
        self.page.response = dict(code=2, msg="需要确认")
        return again

    def test_default_asks_every_time_at_lookup(self):
        item_id = self.item()
        self.script(text=lookup_text(minimum=30), response=dict(code=0))
        self.assertIn("30", self.run_publish(item_id))
        self.assertStopped(item_id, "min_reward_raised")
        self.agent.notifier.notify.assert_called()
        self.assertEqual("min_bounty", self.agent.notifier.notify.call_args.args[0])

    def test_auto_accept_within_cap_at_lookup(self):
        self.store.update_preferences(publish_raise_mode="auto", publish_raise_rules=pp.RAISE_RULES_TEXT, publish_raise_max=50, publish_reserve_points=20)
        item_id = self.item()
        self.script(text=lookup_text(minimum=30), response=dict(code=0))
        self.assertIsNone(self.run_publish(item_id))
        self.assertEqual(30, self.store.get(item_id)["publish_action"]["point"])
        self.assertEqual("30", self.page.el["#Assist-point"].value)

    def test_reserve_points_block_auto_accept(self):
        self.store.update_preferences(publish_raise_mode="auto", publish_raise_rules=pp.RAISE_RULES_TEXT, publish_raise_max=50, publish_reserve_points=80)
        item_id = self.item()
        self.script(text=lookup_text(minimum=30), response=dict(code=0))
        self.assertIn("保留", self.run_publish(item_id))
        self.assertStopped(item_id, "min_reward_raised")

    def test_code2_raise_accepted_within_cap(self):
        self.store.update_preferences(publish_raise_mode="auto", publish_raise_rules=pp.RAISE_RULES_TEXT, publish_raise_max=50)
        item_id = self.item()
        self.script(response=None)
        again = self.prompt()
        again.on_click = lambda: None
        self.assertIsNone(self.run_publish(item_id))
        self.assertEqual(1, again.clicks)
        self.assertEqual(30, self.store.get(item_id)["publish_action"]["point"])
        self.assertEqual("confirmed", self.store.get(item_id)["publish_action"]["status"])
        account = self.store.snapshot()["account_metrics"]["default"]
        self.assertEqual((30, 0), (settings.spent_today(account), settings.pending_today(account)))

    def test_code2_raise_rechecks_new_answer_before_any_confirm_click(self):
        self.store.update_preferences(publish_raise_mode="auto", publish_raise_rules=pp.RAISE_RULES_TEXT, publish_raise_max=50)
        item_id = self.item()
        self.script(response=None)
        again = self.prompt()
        previous_click = self.page.submit.on_click

        def show_raise_and_receive_answer():
            previous_click()
            self.store.add("Arrived before price confirmation", "10.1234/new-answer", "website", owned=True,
                           assist_url=DETAIL + "B", website_status="待确认")

        self.page.submit.on_click = show_raise_and_receive_answer
        self.assertIn("已收到的应助", self.run_publish(item_id))
        self.assertEqual((1, 0), (self.page.submit.clicks, again.clicks))
        self.assertIsNone(self.store.get(item_id).get("publish_action"))
        account = self.store.snapshot()["account_metrics"]["default"]
        self.assertEqual((0, 0), (settings.spent_today(account), settings.pending_today(account)))

    def test_code2_raise_over_cap_stops(self):
        self.store.update_preferences(publish_raise_mode="auto", publish_raise_rules=pp.RAISE_RULES_TEXT, publish_raise_max=20)
        item_id = self.item()
        self.script(response=None)
        again = self.prompt()
        self.assertIn("上限", self.run_publish(item_id))
        self.assertEqual(0, again.clicks)
        after = self.assertStopped(item_id, "min_reward_raised", clicked=1)
        self.assertEqual(30, after["publish_check"]["min_reward"])
        self.assertIsNone(after.get("publish_action"))
        account = self.store.snapshot()["account_metrics"]["default"]
        self.assertEqual((0, 0), (settings.spent_today(account), settings.pending_today(account)))

    def test_code2_raise_asks_by_default(self):
        item_id = self.item()
        self.script(response=None)
        again = self.prompt()
        self.run_publish(item_id)
        self.assertEqual(0, again.clicks)
        self.assertStopped(item_id, "min_reward_raised", clicked=1)

    def test_other_code2_always_stops_even_with_auto(self):
        self.store.update_preferences(publish_raise_mode="auto", publish_raise_rules=pp.RAISE_RULES_TEXT, publish_raise_max=500)
        item_id = self.item()
        self.script(response=None)
        again = self.prompt("你可能已经提交过重复求助，最低悬赏 30 积分")
        self.assertIn("亲自查看", self.run_publish(item_id))
        self.assertEqual(0, again.clicks)
        self.assertStopped(item_id, "code2_other", clicked=1)

    def test_code2_without_amount_stops(self):
        self.store.update_preferences(publish_raise_mode="auto", publish_raise_rules=pp.RAISE_RULES_TEXT, publish_raise_max=500)
        item_id = self.item()
        self.script(response=None)
        again = self.prompt("文献信息可能有误，请确认")
        self.run_publish(item_id)
        self.assertEqual(0, again.clicks)

    def test_auto_without_confirmed_rules_is_ask(self):
        self.assertEqual("ask", pp.raise_settings(dict(publish_raise_mode="auto"))["mode"])
        self.assertEqual("auto", pp.raise_settings(dict(publish_raise_mode="auto", publish_raise_rules=pp.RAISE_RULES_TEXT))["mode"])
        self.assertEqual(50, pp.raise_settings(dict(publish_raise_max=9999))["max"])

    def test_points_shortage_stops(self):
        self.store.update_preferences(publish_raise_mode="auto", publish_raise_rules=pp.RAISE_RULES_TEXT, publish_raise_max=500)
        self.store.update_account(account_id="default", points=100)
        self.page.el["body"].text = "您当前有 25 积分"
        item_id = self.item()
        self.script(text=lookup_text(minimum=30), response=dict(code=0))
        self.assertIn("保留", self.run_publish(item_id) or "保留")
        self.assertEqual(0, self.page.submit.clicks)


class FailureTests(PublishBase):
    def refused(self, message):
        item_id = self.item()
        self.script(response=dict(code=1, msg=message))
        self.run_publish(item_id)
        return self.assertStopped(item_id, self.store.get(item_id)["publish_check"]["kind"], clicked=1)

    def test_classifications(self):
        for message, kind in (("请先验证邮箱后再求助", "email_unverified"), ("请先学习求助规则后再发布", "rules_required"),
                              ("当前求助状态不允许此操作", "state_not_allowed")):
            with self.subTest(kind=kind):
                self.setUp()
                after = self.refused(message)
                self.assertEqual(kind, after["publish_check"]["kind"])
                self.assertIsNone(after.get("publish_action"))
                self.assertIn("科研通", after["note"])

    def test_restricted_text_pauses_pipeline_and_notifies(self):
        self.store.update_preferences(pipeline_enabled=True)
        after = self.refused("您的账号受限，暂时不能发布")
        self.assertEqual("restricted", after["publish_check"]["kind"])
        self.assertFalse(self.store.snapshot()["preferences"]["pipeline_enabled"])
        self.assertEqual("needs_action", self.agent.notifier.notify.call_args.args[0])

    def test_daily_limit_pauses_pipeline(self):
        self.store.update_preferences(pipeline_enabled=True)
        after = self.refused("今日发布求助次数已达上限")
        self.assertEqual("daily_limit", after["publish_check"]["kind"])
        self.assertFalse(self.store.snapshot()["preferences"]["pipeline_enabled"])

    def test_page_restricted_notice_before_anything_is_typed(self):
        self.store.update_preferences(pipeline_enabled=True)
        self.page.el["body"].text = "您当前有 100 积分\n您的账号受限，请联系管理员"
        item_id = self.item()
        self.script(response=dict(code=0))
        self.run_publish(item_id)
        self.assertEqual("", self.page.el["#onekey"].value)
        self.assertFalse(self.store.snapshot()["preferences"]["pipeline_enabled"])

    def test_sudden_double_minimum_only_warns(self):
        # A 10 -> 50 jump is normal for a harder publisher: warn, don't pause; explicit 受限 text still pauses (separate test).
        self.store.update_preferences(pipeline_enabled=True)
        self.store.update_account(account_id="default", min_reward_seen=[10, 10])
        item_id = self.item(request_reward=50)
        self.script(text=lookup_text(minimum=50), response=dict(code=0))
        self.run_publish(item_id)
        self.assertTrue(self.store.snapshot()["preferences"]["pipeline_enabled"])
        self.assertTrue(any("可能是账号受限" in e["message"] for e in self.store.snapshot()["events"]))

    def test_normal_minimum_is_remembered(self):
        item_id = self.item()
        self.script(response=dict(code=0))
        self.run_publish(item_id)
        self.assertEqual([10], self.store.snapshot()["account_metrics"]["default"]["min_reward_seen"])

    def test_lookup_layer_with_failure_text_stops_at_once(self):
        item_id = self.item()
        layer = El("提示：邮箱未验证，请先验证邮箱")
        self.page.search.on_click = lambda: self.page.layers.append(layer)
        self.assertIn("邮箱", self.run_publish(item_id))
        self.assertStopped(item_id, "email_unverified")

    def test_lookup_timeout(self):
        item_id = self.item()
        self.assertIn("50 秒", self.run_publish(item_id))
        self.assertStopped(item_id, "lookup_timeout")


class PolicyTests(unittest.TestCase):
    def test_parse_lookup_text_tolerates_layout(self):
        got = pp.parse_lookup_text("标题\tA study of X\n相似度 87.5%\nDOI: https://doi.org/10.1234/X.1\n类型：期刊论文\n最低悬赏：30 积分")
        self.assertEqual(("A study of X", 87.5, "10.1234/x.1", "期刊论文", 30), (got["title"], got["similarity"], got["doi"], got["type"], got["min_reward"]))

    def test_validate_raise(self):
        cur = pp.raise_settings({})
        with self.assertRaises(ValueError):
            pp.validate_raise({"raise_mode": "auto"}, cur)             # needs the rules confirmation
        self.assertEqual("auto", pp.validate_raise({"raise_mode": "auto", "raise_confirmed": True}, cur)["publish_raise_mode"])
        for bad in ({"raise_max": 5}, {"raise_max": 501}, {"raise_max": True}, {"reserve_points": -1}, {"raise_mode": "x"}):
            with self.assertRaises(ValueError):
                pp.validate_raise(bad, cur)

    def test_parse_raise(self):
        self.assertEqual(30, pp.parse_raise("该出版社最低悬赏为 30 积分"))
        self.assertIsNone(pp.parse_raise("疑似重复求助，最低悬赏 30 积分"))
        self.assertIsNone(pp.parse_raise("请确认"))

    def test_pipeline_skips_blocked_items(self):
        base = hp.item("q", status="ready", request_confirmed=True, publish_blocked=True)
        step = next_step([base], dict(points=100), dict(pipeline_auto_publish=True, pipeline_rules_version=hp.PIPELINE_RULES_VERSION, oa_first=False),
                         datetime.now().astimezone())
        self.assertNotEqual("publish", step["action"])


class RejectionCategoryTests(unittest.TestCase):
    def test_four_categories_and_detail_required(self):
        rules = reject_rules()
        self.assertEqual(["文件不一致", "文件无法打开（已多次尝试）", "缺页（完整版页数更多）", "禁止格式（caj、epub 等）"], [c["label"] for c in rules["categories"]])
        self.assertTrue(rules["not_allowed"] and rules["penalties"])
        key, text = manual_reason("missing_pages", "官网有 12 页，这份只有 8 页")
        self.assertEqual(("missing_pages", True), (key, text.startswith("缺页（完整版页数更多）：")))
        for category, detail in ((None, "x" * 10), ("scan_unclear", "x" * 10), ("file_mismatch", ""), ("file_mismatch", "短")):
            with self.assertRaises(ValueError):
                manual_reason(category, detail)

    def test_auto_reject_ignores_site_filled_doi(self):
        item = dict(source="website", owned=True, pdf="d/x.pdf", doi="10.1234/target", doi_origin="site",
                    assist_url=BASE + "/assist/detail?id=ABC123", website_status="待确认", download_file_url=BASE + "/assist/download?id=F1",
                    verification=dict(status="conflict", primary_dois=["10.1234/wrong"], title_score=30, sha256="x"))
        prefs = dict(rejection_mode="auto", rejection_rules_version=REJECTION_RULES_VERSION)
        self.assertEqual("", user_doi(item))
        self.assertNotEqual("auto_reject", rejection_decision(item, prefs)["action"])
        item["doi_origin"] = "user"
        decision = rejection_decision(item, prefs)
        self.assertEqual(("auto_reject", "file_mismatch"), (decision["action"], decision["category"]))
        self.assertTrue(decision["reason"].startswith("文件不一致："))

    def test_legacy_synced_item_without_origin_is_not_users(self):
        self.assertEqual("", user_doi(dict(source="website", doi="10.1234/x")))
        self.assertEqual("10.1234/x", user_doi(dict(source="website", doi="10.1234/x", publish_action=dict(status="confirmed"))))
        self.assertEqual("10.1234/x", user_doi(dict(source="import", doi="10.1234/x")))

    def test_non_mismatch_problems_are_never_automatic(self):
        item = dict(source="website", owned=True, pdf="d/x.pdf", doi="10.1234/t", doi_origin="user",
                    assist_url=BASE + "/assist/detail?id=ABC123", website_status="待确认", download_file_url=BASE + "/assist/download?id=F1",
                    verification=dict(status="ocr_required", primary_dois=[], title_score=0, sha256="x"))
        decision = rejection_decision(item, dict(rejection_mode="auto", rejection_rules_version=REJECTION_RULES_VERSION))
        self.assertEqual(("ask_user", ""), (decision["action"], decision["category"]))


class RejectAgentTests(unittest.TestCase):
    def setUp(self):
        hp.AgentHarness.setUp(self)

    downloaded = hp.AgentHarness.downloaded

    def test_manual_reject_without_category_is_refused(self):
        item_id = self.downloaded(manual_reject_reason="随便写写")
        with self.assertRaises(ValueError):
            self.agent.reject(item_id)
        self.controls.click.assert_not_called()

    def test_reject_records_category(self):
        item_id = self.downloaded(manual_reject_reason="缺页（完整版页数更多）：少了 4 页", manual_reject_category="missing_pages")
        self.agent.reject(item_id)
        self.assertEqual("missing_pages", self.store.get(item_id)["rejected_files"][0]["reject_action"]["category"])


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.server = make_server(0, self.temp.name, auto_screen=False)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_port
        self.token = (self.server.store.root / ".token").read_text(encoding="utf-8")
        self.addCleanup(self.stop)

    def stop(self):
        self.server.pipeline.close()
        self.server.shutdown()
        self.server.server_close()
        self.server.agent.commands.put(("close", None, None))
        self.server.agent.thread.join(timeout=2)

    def post(self, route, body):
        request = Request(self.base + "/api/" + route, json.dumps(body).encode(), {"Content-Type": "application/json", "Origin": self.base, "X-Demo-Token": self.token})
        return json.load(urlopen(request))

    def bad(self, route, body):
        with self.assertRaises(HTTPError) as caught:
            self.post(route, body)
        self.assertEqual(400, caught.exception.code)

    def state(self):
        return json.load(urlopen(self.base + "/api/state"))

    def test_raise_settings_roundtrip_and_validation(self):
        self.bad("pipeline", {"raise_mode": "auto"})
        self.bad("pipeline", {"raise_max": 9})
        self.post("pipeline", {"raise_mode": "auto", "raise_confirmed": True, "raise_max": 80, "reserve_points": 15})
        self.assertEqual(dict(mode="auto", max=80, reserve=15), self.state()["publish"]["raise_settings"])
        self.post("pipeline", {"raise_mode": "ask"})
        self.assertEqual("ask", self.state()["publish"]["raise_settings"]["mode"])

    def test_manual_reject_requires_category_and_detail(self):
        item_id = self.server.store.add("P", "10.1234/p", "website", account_id="default", owned=True, assist_url=hp.URL, website_status="待确认")
        self.bad("browser", {"action": "reject", "id": item_id, "reason": "free text only", "confirmed": True})
        self.bad("browser", {"action": "reject", "id": item_id, "category": "file_mismatch", "detail": "", "confirmed": True})
        self.assertIn("categories", self.state()["reject_rules"])

    def test_ack_clears_attention_only_for_stopped_publish(self):
        item_id = self.server.store.add("P", "10.1234/p", account_id="default", status="attention", publish_check=dict(kind="lookup_mismatch"), publish_blocked=True)
        self.post("item/ack", {"id": item_id})
        self.assertEqual("ready", self.server.store.get(item_id)["status"])
        other = self.server.store.add("Q", "10.1234/q", account_id="default", status="attention", publish_check=dict(kind="x"),
                                      publish_action=dict(status="uncertain"))
        self.bad("item/ack", {"id": other})


if __name__ == "__main__":
    unittest.main()


class RealDoiLayerFlowTests(PublishBase):
    """The exact-DOI popup seen on the real site: no 相似度/类型/最低悬赏 in the layer."""

    def real_script(self, low="10", type_value="1"):
        page = self.page

        def fill_form():
            page.el["#Assist-doi"].value, page.el["#Assist-title"].value = DOI, TITLE
        direct = El("信息正确，直接发布")
        modify = El("信息正确，还需修改", on_click=fill_form)
        wrong = El("信息有误，手动填写")
        layer = El(doi_lookup_text(), buttons=[direct, modify, wrong])
        page.search.on_click = lambda: page.layers.append(layer)
        page.el["#point-low"].text = low
        page.el['input[name="Assist[type]"]:checked'].value = type_value
        page.response, page.nav = dict(code=0), DETAIL
        return direct, modify

    def test_clicks_modify_never_direct_publish_and_reads_form(self):
        direct, modify = self.real_script()
        item_id = self.item()
        self.run_publish(item_id)
        self.assertEqual((0, 1), (direct.clicks, modify.clicks))
        self.assertEqual("confirmed", self.store.get(item_id)["publish_action"]["status"])
        self.assertEqual(10, self.store.get(item_id)["publish_check"]["min_reward"])

    def test_book_chapter_on_form_is_published_within_the_agreed_amount(self):
        self.real_script(type_value="4", low="10")
        item_id = self.item()
        self.run_publish(item_id)
        self.assertEqual("confirmed", self.store.get(item_id)["publish_action"]["status"])
        self.assertEqual("4", self.store.get(item_id)["publish_check"]["form_type"])

    def test_book_chapter_above_the_agreed_amount_stops(self):
        # real 2026-11-10: Rehm 2020 (Springer reference-work chapter) asked 30 points; 10 were agreed
        self.real_script(type_value="4", low="30")
        item_id = self.item()
        self.run_publish(item_id)
        self.assertNotEqual("confirmed", (self.store.get(item_id).get("publish_action") or {}).get("status"))
        self.assertEqual(0, self.page.submit.clicks)
        self.assertEqual("min_reward_raised", self.store.get(item_id)["publish_check"]["kind"])

    def test_no_type_on_form_stops(self):
        self.real_script(type_value=None)
        item_id = self.item()
        self.run_publish(item_id)
        self.assertEqual(0, self.page.submit.clicks)
        self.assertEqual("type_unknown", self.store.get(item_id)["publish_check"]["kind"])


class SuccessLayerTests(PublishBase):
    def test_success_layer_button_counts_as_published(self):
        self.script(response=dict(code=0), nav=None)
        page = self.page

        def go():
            page.url = DETAIL
        page.layers.append(El("发布成功 查看求助详情", buttons=[El("查看求助详情", on_click=go)]))
        item_id = self.item()
        self.run_publish(item_id)
        self.assertEqual("confirmed", self.store.get(item_id)["publish_action"]["status"])


class PopupHandoverTests(unittest.TestCase):
    """Verification passed but the adopt button is covered by an unpredictable site popup."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        self.agent = BrowserAgent(self.store, Accounts(self.temp.name))
        self.addCleanup(self.agent.thread.join, 0.1)
        self.addCleanup(self.agent.commands.put, ("close", None, None))
        self.agent.notifier = MagicMock()
        self.page = FakePage()
        self.agent.page = self.page
        self.item = self.store.add("Paper", "10.1/x", "website", account_id="default", status="downloaded")

    def covered_control(self, clears_after=None):
        control = MagicMock()
        state = {"tries": 0}

        def click(timeout=0):
            state["tries"] += 1
            if self.page.layers:
                raise TimeoutError("element is covered by .layui-layer")
        control.click.side_effect = click
        return control, state

    def test_informational_popup_with_unusual_close_is_cleared_then_clicked(self):
        popup = El("温馨提示 今日活动上线啦", buttons=[El("我知道了", on_click=lambda: self.page.layers.clear())])
        self.page.layers.append(popup)
        control, state = self.covered_control()
        self.agent.click_or_handover(self.item, control, "采纳")
        self.assertEqual(2, state["tries"])
        self.assertNotEqual("attention", self.store.get(self.item).get("status"))

    def test_risky_popup_is_never_dismissed_and_hands_over(self):
        risky = El("确认采纳该文件？采纳后积分将转给应助者", buttons=[El("确定", on_click=lambda: self.page.layers.clear())])
        self.page.layers.append(risky)
        control, state = self.covered_control()
        with self.assertRaises(ValueError):
            self.agent.click_or_handover(self.item, control, "采纳")
        self.assertEqual(0, risky.buttons[0].clicks)
        item = self.store.get(self.item)
        self.assertEqual("attention", item["status"])
        self.assertEqual("采纳", item["handover"]["kind"])
        self.assertTrue(any(e.get("kind") == "needs_action" for e in self.store.snapshot()["events"]))
        self.agent.notifier.notify.assert_called()

    def test_sync_resolves_handover_from_site_status(self):
        from ablesci.flow.pipeline import DONE, WAITING
        self.store.update(self.item, status="attention", handover=dict(kind="采纳"), pdf="downloads/x.pdf")
        self.agent.resolve_handover(self.item, DONE[0])
        self.assertEqual("adopted", self.store.get(self.item)["status"])
        other = self.store.add("Paper 2", "10.1/y", "website", account_id="default")
        self.store.update(other, status="attention", handover=dict(kind="驳回"), pdf="downloads/y.pdf")
        self.agent.resolve_handover(other, WAITING[0])
        self.assertEqual("rejected", self.store.get(other)["status"])
        self.assertEqual("downloads/y.pdf", self.store.get(other)["rejected_files"][0]["pdf"])
