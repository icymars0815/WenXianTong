"""Line selection, original filenames, no double highspeed, failure messages, title fill, CORE key handling. All mocked."""
from contextlib import nullcontext
import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.request import Request, urlopen

from ablesci.website import download_lines as dl
from ablesci.cli.kytdl import cmd_result, cmd_retry
from ablesci.server.app import make_server
from ablesci.server.api_items import route_browser
from ablesci.server.mcp_api import McpApi
from ablesci.flow import settings
from ablesci.flow.core import Store
from ablesci.website.browser_agent import RetryScheduled, SessionExpired
from ablesci.website.download_worker import DownloadWorker
from ablesci.website.download_policy import RULES_VERSION, validate_download_settings, download_settings
from ablesci.flow.pipeline import Pipeline, stage_of
from ablesci.website.accounts import Accounts
from tests import helpers as hp


class FakeStore:
    def __init__(self):
        self.lock = threading.RLock()
        self.data = {}

    def save(self):
        pass


class SelectLineTests(unittest.TestCase):
    def probe_of(self, speeds, log):
        def probe(line, secs):
            log.append((line, secs))
            return speeds[line]
        return probe

    def test_full_probe_picks_fastest(self):
        log = []
        result = dl.select_line([2, 1, 3], self.probe_of({1: 4000, 2: 900, 3: 12000}, log), {}, 15)
        self.assertEqual((3, "full"), (result["chosen"], result["mode"]))
        self.assertEqual([(2, 15), (1, 15), (3, 15)], log)
        self.assertEqual([3, 1, 2], dl.order_after(3, result["measured"]))

    def test_history_starts_with_fastest_and_shortens_probe(self):
        log = []
        result = dl.select_line([1, 2, 3], self.probe_of({1: 100, 2: 9000, 3: 100}, log), {1: 500, 2: 10000, 3: 800}, 15)
        self.assertEqual(([(2, 10)], 2, "history"), (log, result["chosen"], result["mode"]))

    def test_history_favourite_gone_slow_falls_back_to_full(self):
        log = []
        result = dl.select_line([1, 2, 3], self.probe_of({1: 6000, 2: 100, 3: 300}, log), {1: 500, 2: 10000, 3: 800}, 30)
        self.assertEqual((1, "history_then_full"), (result["chosen"], result["mode"]))
        self.assertEqual({10}, {s for _, s in log})

    def test_finished_during_probe_stops_probing(self):
        log = []
        result = dl.select_line([1, 2, 3], lambda line, secs: log.append(line) or None, {}, 15)
        self.assertEqual(([1], True), (log, result["done"]))

    def test_switch_rule_needs_sixty_seconds_below_half(self):
        watch = dl.SwitchWatch(1, {1: 5000, 2: 20000, 3: 1000})
        self.assertIsNone(watch.observe(0, 11000))           # >= half of 20000 -> fine
        self.assertIsNone(watch.observe(10, 4000))
        self.assertIsNone(watch.observe(69, 4000))
        self.assertEqual(2, watch.observe(70, 4000))
        watch = dl.SwitchWatch(1, {1: 5000, 2: 20000})
        watch.observe(0, 1000)
        watch.observe(30, 15000)                              # recovered: timer resets
        self.assertIsNone(watch.observe(100, 1000))
        self.assertIsNone(dl.SwitchWatch(1, {1: 5000}).observe(0, 1))   # no other line with history

    def test_history_by_hour_is_persisted_and_recent_only(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(temp)
            history = dl.SpeedHistory(store, clock=lambda: 1_800_000_000)
            history.record(2, 8000, 1_800_000_000 - 3600 * 24)       # same hour yesterday
            history.record(2, 4000, 1_800_000_000 - 3600 * 24 * 2)
            history.record(1, 9000, 1_800_000_000 - 3600 * 24 * 30)  # too old
            history.record(3, 7000, 1_800_000_000 - 3600 * 5)        # different hour
            again = dl.SpeedHistory(Store(temp), clock=lambda: 1_800_000_000)
            self.assertEqual(6000, again.expected(2))
            self.assertIsNone(again.expected(1))
            self.assertIsNone(again.expected(3))

    def test_probe_settings_validated(self):
        self.assertEqual(15, download_settings({})["probe_seconds"])
        self.assertTrue(download_settings({})["probe_enabled"])
        self.assertEqual({"download_probe_seconds": 5}, validate_download_settings({"probe_seconds": 5}))
        for bad in ({"probe_seconds": 4}, {"probe_seconds": 61}, {"probe_seconds": "15"}, {"probe_enabled": 1}):
            with self.assertRaises(ValueError):
                validate_download_settings(bad)

    def test_size_text_and_failure_texts(self):
        self.assertIn("14.9 MB", dl.plan_text(int(14.9 * 1024 * 1024), 10 * 1024, 10))
        self.assertIn("智能高速", dl.plan_text(15 * 1024 * 1024, 10 * 1024, 10))
        self.assertIn("暂无速度", dl.plan_text(1000, None, 10))
        cases = (("3 条普通线路均未完成", "site_slow"), ("页面提示失败", "line_error"), ("官网文件已删除", "file_deleted"),
                 ("高速通道未完成，已停止", "highspeed_failed"), ("下载已停止", "stopped"), ("收到文件但 PDF 解析失败", "bad_file"))
        for text, kind in cases:
            self.assertEqual(kind, dl.explain_failure(text)["kind"], text)
        self.assertEqual("login_expired", dl.explain_failure("账户会话已失效，请点击账户登录")["kind"])
        self.assertTrue(all(dl.explain_failure(t)["advice"] for t, _ in cases))

    def test_safe_filename_only_replaces_illegal_characters(self):
        self.assertEqual("Smith et al. 2020 - Is it good_ A study.pdf", dl.safe_filename("Smith et al. 2020 - Is it good? A study.pdf"))
        self.assertEqual("c.pdf", dl.safe_filename("a/b\\c.pdf"))
        self.assertEqual("_CON.pdf", dl.safe_filename("CON.pdf"))
        self.assertEqual("x.pdf", dl.safe_filename("x.pdf. "))
        self.assertEqual("", dl.safe_filename("..."))
        self.assertLessEqual(len(dl.safe_filename("a" * 400 + ".pdf")), 150)


class HighspeedSpendingTests(hp.DownloadHarness, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.prefs(smart_mode=True, smart_rules=settings.SMART_RULES, smart_config=dict(reserve=50, daily_cap=10),
                   download_highspeed="force", download_highspeed_chosen=True, rules_version=RULES_VERSION)
        self.store.update_account("default", points=100)
        self.outcomes = ["complete"]

    def spend(self, when=None):
        account = self.store.snapshot()["account_metrics"]["default"]
        return settings.spent_today(account, when), settings.pending_today(account, when)

    def change_entry(self, *, missing=False, fail=None):
        original = self.agent.page.locator.side_effect

        def locator(selector, **kwargs):
            button = original(selector, **kwargs)
            if selector == "#download-highspeed-direct":
                if missing:
                    button.count.return_value = 0
                if fail:
                    button.click.side_effect = fail
            return button

        self.agent.page.locator.side_effect = locator
        self.addCleanup(setattr, self.agent.page.locator, "side_effect", original)
        return original

    def assert_no_payment_attempt(self):
        self.assertEqual([], self.clicked)
        item = self.store.get(self.item)
        self.assertFalse(item.get("highspeed_paid"))
        self.assertFalse(item.get("highspeed_clicks"))
        self.assertFalse(item.get("highspeed_payment"))

    def test_force_and_smart_protect_the_reserve(self):
        self.store.update_account("default", points=51)
        for mode in ("force", "smart"):
            with self.subTest(mode=mode):
                self.prefs(download_highspeed=mode)
                self.outcomes = ["stalled"] * 3 if mode == "smart" else []
                _, error = self.run_download()
                self.assertIn("保留", error)
                self.assert_no_payment_attempt()
                self.assertEqual((0, 0), self.spend())

    def test_exact_reserve_and_zero_reserve_allow_a_confirmed_charge(self):
        self.store.update_account("default", points=52)
        _, error = self.run_download()
        self.assertIsNone(error)
        self.assertEqual((2, 0), self.spend())
        self.store.update(self.item, highspeed_paid=[])
        self.prefs(smart_config=dict(reserve=0, daily_cap=10))
        self.store.update_account("default", points=2)
        self.outcomes = ["complete"]
        _, error = self.run_download()
        self.assertIsNone(error)
        self.assertEqual((4, 0), self.spend())
        self.assertEqual("confirmed", self.store.get(self.item)["highspeed_paid"][0]["status"])

    def test_unknown_live_balance_cannot_use_fresh_or_stale_stored_balance(self):
        self.agent.read_points = MagicMock(return_value=None)
        for age in (1, 30):
            with self.subTest(minutes_since_sync=age):
                synced = datetime.now().astimezone() - timedelta(minutes=age)
                self.store.update_account("default", points=950, last_sync_time=synced.isoformat())
                _, error = self.run_download()
                self.assertIn("无法核实当前积分余额", error)
                self.assert_no_payment_attempt()
                self.assertEqual((0, 0), self.spend())

    def test_elapsed_attempt_balance_needs_a_fresh_read(self):
        self.agent.HIGHSPEED_BALANCE_MAX_AGE = 0
        self.agent.limiter = None
        self.agent.context.new_page.return_value.url = hp.BASE + "/my/assist-my-set"
        self.agent.read_points = MagicMock(side_effect=[100, None])
        download_page = self.agent.page
        _, error = self.run_download()
        self.assertIn("无法核实当前积分余额", error)
        self.assert_no_payment_attempt()
        self.agent.context.new_page.return_value.close.assert_called_once_with()
        self.assertIs(download_page, self.agent.page)

    def test_fresh_balance_after_long_wait_applies_the_reserve(self):
        self.agent.HIGHSPEED_BALANCE_MAX_AGE = 0
        self.agent.limiter = None
        self.agent.context.new_page.return_value.url = hp.BASE + "/my/assist-my-set"
        self.agent.read_points = MagicMock(side_effect=[100, 51])
        _, error = self.run_download()
        self.assertIn("保留", error)
        self.assert_no_payment_attempt()
        self.assertEqual(51, self.store.snapshot()["account_metrics"]["default"]["points"])

    def test_cross_origin_balance_page_is_not_read(self):
        self.agent.HIGHSPEED_BALANCE_MAX_AGE = 0
        self.agent.limiter = None
        self.agent.context.new_page.return_value.url = "https://example.invalid/my/assist-my-set"
        self.agent.read_points = MagicMock(return_value=100)
        _, error = self.run_download()
        self.assertIn("无法核实当前积分余额", error)
        self.agent.read_points.assert_called_once_with()
        self.assert_no_payment_attempt()

    def test_expired_auxiliary_page_keeps_the_download_worker_context(self):
        worker = object.__new__(DownloadWorker)
        worker.store, worker.accounts = self.store, self.agent.accounts
        download_page, context = MagicMock(), MagicMock()
        worker.page, worker.context = download_page, context
        worker.main = MagicMock()
        worker.main.fetch_state.return_value = {"cookies": [], "origins": []}
        worker.stop = threading.Event()
        worker.ensure = MagicMock()
        worker.limiter = MagicMock()
        worker.limiter.slot.return_value = nullcontext()
        worker.read_points = MagicMock()
        worker._refreshed = False
        worker.HIGHSPEED_BALANCE_MAX_AGE = 0
        balance_page = context.new_page.return_value
        balance_page.url = hp.BASE + "/site/login"

        with patch.object(worker, "assert_mcp_authority", wraps=worker.assert_mcp_authority) as authority:
            with self.assertRaisesRegex(SessionExpired, "账户登录状态已失效"):
                worker.highspeed_balance(100, 0)
            authority.assert_called_once_with()

        self.assertIs(download_page, worker.page)
        self.assertIs(context, worker.context)
        self.assertFalse(worker._refreshed)
        worker.ensure.assert_not_called()
        worker.main.fetch_state.assert_not_called()
        worker.read_points.assert_not_called()
        worker.limiter.slot.assert_called_once_with(worker.stop)
        download_page.close.assert_not_called()
        context.close.assert_not_called()
        balance_page.goto.assert_called_once_with(hp.BASE + "/my/assist-my-set", wait_until="domcontentloaded", timeout=45000)
        balance_page.close.assert_called_once_with()

    def test_live_free_path_ignores_paid_reserve_and_daily_cap(self):
        self.store.update_account("default", points=500)
        self.prefs(smart_config=dict(reserve=999, daily_cap=10), rules_version="")
        settings.record_spend(self.store, "default", 10)
        _, error = self.run_download()
        self.assertIsNone(error)
        self.assertEqual(["highspeed"], self.clicked)
        self.assertEqual("free", self.store.get(self.item)["highspeed_paid"][0]["status"])
        self.assertEqual((10, 0), self.spend())

    def test_pending_publish_can_push_balance_below_free_threshold(self):
        self.store.update_account("default", points=500)
        self.prefs(rules_version="")
        self.assertEqual("", self.store.mutate(lambda data: settings.reserve_spend(data, "default", "publish:other", 2)))
        _, error = self.run_download()
        self.assertIn("确认高速下载费用规则", error)
        self.assert_no_payment_attempt()
        self.assertEqual((0, 2), self.spend())

    def test_publish_waits_for_free_highspeed_fee_decision(self):
        self.store.update_account("default", points=500)
        self.prefs(rules_version="")
        publication = self.store.add("Fictional publication", "10.0000/test.publish")
        in_confirmation = threading.Event()
        release_confirmation = threading.Event()
        requesting_publication_lock = threading.Event()
        order, errors = [], []
        original_confirm = self.agent.confirm_highspeed
        original_lock = self.store.site_spending_lock

        def confirm(item_id):
            in_confirmation.set()
            if not release_confirmation.wait(10):
                raise AssertionError("test did not release the high-speed confirmation")
            outcome = original_confirm(item_id)
            order.append("free decision")
            return outcome

        def publish():
            attempt = self.agent.reserve_publication(publication, "default", 10, "", {}, 500)
            order.append("publish reserved")
            self.assertEqual(10, attempt["point"])

        def run(action):
            try:
                action()
            except Exception as exc:
                errors.append(exc)

        download_thread = threading.Thread(target=run, args=(lambda: self.agent.download(self.item),))
        publish_thread = threading.Thread(target=run, args=(publish,))

        def observe_lock(account_id):
            lock = original_lock(account_id)
            if threading.current_thread() is publish_thread:
                requesting_publication_lock.set()
            return lock

        self.agent.confirm_highspeed = confirm
        # This test isolates account spending serialization while the answered item is still open.
        with (patch.object(self.agent, "assert_publish_gate"),
              patch.object(self.store, "site_spending_lock", side_effect=observe_lock)):
            download_thread.start()
            try:
                self.assertTrue(in_confirmation.wait(5))
                publish_thread.start()
                self.assertTrue(requesting_publication_lock.wait(5))
                self.assertTrue(original_lock("default").locked())
                self.assertIsNone(self.store.get(publication).get("publish_action"))
            finally:
                release_confirmation.set()
                download_thread.join(5)
                if publish_thread.ident is not None:
                    publish_thread.join(5)
        self.assertFalse(download_thread.is_alive() or publish_thread.is_alive())
        self.assertEqual([], errors)
        self.assertEqual(["free decision", "publish reserved"], order)
        self.assertEqual((0, 10), self.spend())
        self.assertEqual("free", self.store.get(self.item)["highspeed_paid"][0]["status"])

    def test_paid_retry_rechecks_cap_after_click_error(self):
        settings.record_spend(self.store, "default", 8)
        original = self.change_entry(fail=TimeoutError("click was not dispatched in this fixture"))
        with self.assertRaises(RetryScheduled):
            self.agent.download(self.item)
        self.assertFalse(self.store.site_spending_lock("default").locked())
        item = self.store.get(self.item)
        self.assertEqual("retrying", item["status"])
        self.assertEqual("uncertain", item["highspeed_payment"]["status"])
        self.assertFalse(item.get("highspeed_paid"))
        self.assertEqual((8, 2), self.spend())
        self.assertEqual([], self.clicked)

        self.agent.page.locator.side_effect = original
        settings.record_spend(self.store, "default", 2)
        self.prefs(mcp_website_actions=True, mcp_actions_account="default")
        api = McpApi(self.store, self.agent.accounts, None, None, lambda: True)
        context = SimpleNamespace(store=self.store, accounts=self.agent.accounts, agent=self.agent, pipeline=None, mcp_api=api)
        item = dict(self.store.get(self.item), stage="fulfilled")
        client = SimpleNamespace(state=lambda: {"items": [item]},
                                 post=lambda path, body: route_browser(context, None, body, path, None))
        with patch.object(self.agent, "enqueue") as enqueue:
            reply, _ = cmd_retry(client, SimpleNamespace(id=self.item))
            self.assertTrue(reply["ok"])
            self.assertEqual(("download", self.item), enqueue.call_args.args[:2])
        self.assertEqual(0, self.store.get(self.item)["highspeed_clicks"])
        _, error = self.run_download()
        self.assertIn("超过智能模式每日上限", error)
        self.assertEqual((10, 2), self.spend())
        self.assertEqual([], self.clicked)
        item = self.store.get(self.item)
        self.assertEqual("daily_cap", item["spending_wait"]["kind"])
        account = self.store.snapshot()["account_metrics"]["default"]
        self.assertEqual(0, settings.incremental_pending_cost(item, account))

        self.prefs(smart_config=dict(reserve=50, daily_cap=12))
        _, error = self.run_download()
        self.assertIsNone(error)
        self.assertEqual((12, 0), self.spend())
        self.assertEqual(["highspeed"], self.clicked)
        self.assertEqual("confirmed", self.store.get(self.item)["highspeed_payment"]["status"])

    def test_missing_entry_leaves_no_reservation(self):
        self.change_entry(missing=True)
        _, error = self.run_download()
        self.assertIn("高速通道入口已变化", error)
        self.assert_no_payment_attempt()
        self.assertEqual((0, 0), self.spend())

    def test_explicit_cancellation_releases_a_new_reservation(self):
        cancel = hp.El("取消")
        text = hp.RULES.replace("扣 2 积分", "扣 5 积分") + " 确认使用高速通道"
        self.agent.visible_layers.return_value = [(hp.El(text, buttons=[cancel]), text)]
        _, error = self.run_download()
        self.assertIn("已取消", error)
        self.assertEqual(1, cancel.clicks)
        self.assertEqual((0, 0), self.spend())
        self.assertFalse(self.store.get(self.item).get("highspeed_paid"))
        self.assertEqual("cancelled", self.store.get(self.item)["highspeed_payment"]["status"])

    def test_unconfirmed_direct_download_can_finish_without_claiming_payment(self):
        self.agent.visible_layers.return_value = []
        _, error = self.run_download()
        self.assertIsNone(error)
        self.agent.save_download.assert_called_once()
        self.assertEqual((0, 2), self.spend())
        self.assertFalse(self.store.get(self.item).get("highspeed_paid"))
        self.assertEqual("uncertain", self.store.get(self.item)["highspeed_payment"]["status"])

    def test_fresh_balance_after_download_covers_only_the_wallet_hold(self):
        self.agent.visible_layers.return_value = []
        revision_before_download = settings.points_revision(self.store, "default")
        _, error = self.run_download()
        self.assertIsNone(error)
        self.assertFalse(settings.refresh_points(self.store, "default", 52, revision_before_download))
        self.assertTrue(settings.balance_reserve_block(
            self.store.snapshot(), "default", "publish:other", 2, balance=52, reserve=50))
        revision = settings.points_revision(self.store, "default")
        self.assertTrue(settings.refresh_points(self.store, "default", 52, revision))
        self.assertFalse(settings.balance_reserve_block(
            self.store.snapshot(), "default", "publish:other", 2, balance=52, reserve=50))
        self.assertEqual((0, 2), self.spend())

        api = McpApi(self.store, self.agent.accounts, None, None, lambda: True)
        client = SimpleNamespace(post=lambda _path, body: api.do_result(body))
        reply, _ = cmd_result(client, SimpleNamespace(id=self.item))
        self.assertEqual({"status": "uncertain", "points": 2}, reply["highspeed_payment"])
        self.assertIn("待核实", reply["payment_note"])

    def test_legacy_history_and_unrelated_spend_do_not_prove_payment(self):
        legacy = dict(file_id="FILE1", time="t", charged=True, mode="force")
        settings.record_spend(self.store, "default", 9)
        self.store.update(self.item, highspeed_clicks=1, highspeed_paid=[legacy])
        _, error = self.run_download()
        self.assertIn("超过智能模式每日上限", error)
        self.assertEqual([], self.clicked)
        self.assertEqual((9, 0), self.spend())
        self.prefs(smart_config=dict(reserve=50, daily_cap=12))
        _, error = self.run_download()
        self.assertIsNone(error)
        self.assertEqual(["highspeed"], self.clicked)
        self.assertEqual((9, 2), self.spend())
        self.assertEqual([legacy], self.store.get(self.item)["highspeed_paid"])
        self.assertEqual("uncertain", self.store.get(self.item)["highspeed_payment"]["status"])

    def test_cross_day_retry_reserves_again_without_double_confirming_unknown_charge(self):
        yesterday = datetime.now().astimezone() - timedelta(days=1)
        original = self.change_entry(fail=TimeoutError("previous click uncertain"))
        with patch("ablesci.website.agent_download.datetime") as clock:
            clock.now.return_value = yesterday
            with self.assertRaises(RetryScheduled):
                self.agent.download(self.item)
        self.assertEqual((0, 2), self.spend(yesterday))
        self.assertEqual((0, 0), self.spend())

        self.agent.page.locator.side_effect = original
        settings.record_spend(self.store, "default", 9)
        _, error = self.run_download()
        self.assertIn("超过智能模式每日上限", error)
        self.assertEqual((0, 2), self.spend(yesterday))
        self.assertEqual((9, 0), self.spend())

        self.prefs(smart_config=dict(reserve=50, daily_cap=12))
        for _ in range(2):
            self.outcomes = ["complete"]
            _, error = self.run_download()
            self.assertIsNone(error)
            self.assertEqual((9, 2), self.spend())
            item = self.store.get(self.item)
            self.assertTrue(item["highspeed_payment"]["prior_day_uncertain"])
            self.assertFalse(item.get("highspeed_paid"))


class AgentTests(hp.DownloadHarness, unittest.TestCase):
    """Reuses the mocked download harness of test_download_settings."""

    def setUp(self):
        super().setUp()

    def test_original_filename_is_kept_under_item_folder(self):
        from ablesci.website.browser_agent import BrowserAgent
        agent = BrowserAgent.__new__(BrowserAgent)
        agent.store, agent.stop = self.store, threading.Event()
        agent.reject = MagicMock()
        download = MagicMock()
        download.suggested_filename = 'Smith 2020: "Citrus" <v2>.pdf'
        download.save_as.side_effect = lambda path: Path(path).write_bytes(b"%PDF-1.4 x")
        with patch("ablesci.website.agent_download.verify_with_metadata", return_value=dict(status="review", reason="x", sha256="y")):
            agent.save_download(self.item, download, "Paper", "10.1234/ok")
        after = self.store.get(self.item)
        self.assertEqual('Smith 2020_ _Citrus_ _v2_.pdf', after["local_filename"])
        self.assertEqual('Smith 2020: "Citrus" <v2>.pdf', after["original_filename"])
        self.assertEqual(Path("downloads") / self.item / after["local_filename"], Path(after["pdf"]))
        self.assertTrue((self.store.root / after["pdf"]).is_file())
        # a second save of the same name never overwrites
        download.suggested_filename = after["original_filename"]
        self.store.update(self.item, status="downloading")
        with patch("ablesci.website.agent_download.verify_with_metadata", return_value=dict(status="review", reason="x", sha256="y")):
            with self.assertRaises(ValueError):
                agent.save_download(self.item, download, "Paper", "10.1234/ok")

    def test_old_style_item_is_untouched(self):
        old = self.store.add("Old", "10.1234/old", pdf="downloads/abc.pdf")
        self.assertEqual("downloads/abc.pdf", self.store.get(old)["pdf"])

    def test_highspeed_is_charged_once_per_file(self):
        self.store.update_account("default", points=100)
        self.prefs(download_highspeed="smart", download_highspeed_chosen=True, rules_version=RULES_VERSION)
        self.outcomes = ["stalled", "stalled", "stalled", "complete"]
        spy, error = self.run_download()
        self.assertIsNone(error)
        self.assertEqual(["highspeed"], self.clicked)
        paid = self.store.get(self.item)["highspeed_paid"]
        self.assertEqual(("FILE1", True), (paid[0]["file_id"], paid[0]["charged"]))
        # same file again: the site charges a file only once, so the next high-speed try is recorded as not charged
        self.store.update(self.item, status="ready", download_failure=None, pdf="")
        self.outcomes = ["stalled", "stalled", "stalled", "complete"]
        spy, error = self.run_download()
        self.assertIsNone(error)
        self.assertEqual(["highspeed", "highspeed"], self.clicked)
        self.assertEqual([True, False], [x["charged"] for x in self.store.get(self.item)["highspeed_paid"]])

    def test_force_mode_repeats_a_paid_file_without_charging(self):
        self.store.update_account("default", points=100)
        self.prefs(download_highspeed="force", download_highspeed_chosen=True, rules_version=RULES_VERSION)
        self.store.update(self.item, highspeed_paid=[dict(file_id="FILE1", time="t", charged=True, mode="force", status="confirmed")],
                          highspeed_clicks=1)
        self.outcomes = ["complete"]
        spy, error = self.run_download()
        self.assertIsNone(error)
        self.assertEqual(["highspeed"], self.clicked)
        self.assertEqual([True, False], [x["charged"] for x in self.store.get(self.item)["highspeed_paid"]])

    def test_item_with_local_pdf_is_not_downloaded_again(self):
        self.store.update(self.item, pdf="downloads/x/a.pdf")
        spy, error = self.run_download()
        self.assertIn("不会重复下载", error)
        self.assertEqual([], self.waits)

    def test_failure_is_explained_and_recorded(self):
        self.store.update_account("default", points=100)
        self.outcomes = ["stalled", "stalled", "stalled"]
        spy, error = self.run_download()
        self.assertIn("建议", error)
        failure = self.store.get(self.item)["download_failure"]
        self.assertEqual("site_slow", failure["kind"])
        self.assertTrue(failure["advice"])

    def test_choose_line_clicks_fastest_and_records_history(self):
        self.agent.line_control = MagicMock()
        speeds = {1: 2000, 2: 30000, 3: 500}
        order_seen = []
        self.agent.line_speed_sample = lambda pending, secs: speeds[order_seen[-1]]
        clicked = []
        self.agent.line_control = lambda n: MagicMock(click=lambda: (clicked.append(n), order_seen.append(n)))
        order_seen.append(1)
        history = dl.SpeedHistory(self.store)
        order, active = self.agent.choose_line(self.item, 1, download_settings({}), [], history)
        self.assertEqual(([2, 1, 3], 2), (order, active))
        self.assertEqual([2, 3, 2], clicked)
        self.assertEqual(30000, history.expected(2))
        probe = self.store.get(self.item)["line_probe"]
        self.assertEqual((2, "full"), (probe["chosen"], probe["mode"]))


class TitleAndCoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        self.pipeline = Pipeline(self.store, Accounts(self.temp.name), MagicMock(), start=False)

    RECORD = dict(status="available", doi="10.1234/oa.test", title="Dietary fibre and gut microbiota", authors=["A One", "B Two"],
                  year=2020, sources=["OpenAlex"], retraction=dict(retracted=False, updates=[]), fetched_at="2026-10-19T10:00:00+00:00")

    def test_doi_only_import_gets_title_and_authors(self):
        item_id = self.store.add("", "10.1234/oa.test", account_id="default")
        with patch("ablesci.flow.pipeline.fetch_metadata", return_value=self.RECORD) as fetched:
            self.pipeline.fill_from_metadata(item_id, "me@example.org")
        fetched.assert_called_once_with("10.1234/oa.test", self.store.root, "me@example.org")
        item = self.store.get(item_id)
        self.assertEqual(("Dietary fibre and gut microbiota", ["A One", "B Two"]), (item["title"], item["authors"]))
        self.assertEqual("Dietary fibre and gut microbiota", item["metadata_ref"]["title"])

    def test_existing_title_is_not_replaced_and_no_lookup(self):
        item_id = self.store.add("My own title", "10.1234/oa.test", account_id="default")
        with patch("ablesci.flow.pipeline.fetch_metadata") as fetched:
            self.assertIsNone(self.pipeline.fill_from_metadata(item_id))
        fetched.assert_not_called()

    def test_unavailable_metadata_leaves_item_alone(self):
        item_id = self.store.add("", "10.1234/oa.test", account_id="default")
        with patch("ablesci.flow.pipeline.fetch_metadata", return_value=dict(status="unavailable")):
            self.assertIsNone(self.pipeline.fill_from_metadata(item_id))
        self.assertEqual("", self.store.get(item_id)["title"])

    def test_oa_run_fills_title_first_and_passes_core_key_cache_and_email(self):
        self.store.update_preferences(core_api_key="CORE-SECRET-123", oa_contact_email="me@example.org")
        item_id = self.store.add("", "10.1234/oa.test", account_id="default", request_confirmed=True)
        seen = {}

        def fetch(doi, dest, email="", **kwargs):
            seen.update(email=email, **kwargs)
            Path(dest).write_bytes(b"%PDF-1.7\n" + b"x" * 100)
            return dict(status="downloaded", oa_status="green", source="CORE", attempts=[], version="acceptedVersion", cached=True,
                        fetched_at="2026-10-19T09:00:00+00:00")
        verified = {}

        def verify(path, title, doi, root, **kwargs):
            verified.update(title=title, **kwargs)
            return dict(status="identity_match", sha256="x")
        with patch("ablesci.flow.pipeline.fetch_metadata", return_value=self.RECORD), patch("ablesci.papers.oa_fetch.fetch_open_access", fetch), \
                patch("ablesci.flow.pipeline.verify_with_metadata", verify):
            self.pipeline.oa_run(item_id)
        self.assertEqual("CORE-SECRET-123", seen["core_api_key"])
        self.assertEqual(self.store.root, seen["cache_root"])
        self.assertEqual("me@example.org", seen["email"])
        self.assertEqual(("Dietary fibre and gut microbiota", "me@example.org"), (verified["title"], verified["email"]))
        check = self.store.get(item_id)["oa_check"]
        self.assertEqual(("acceptedVersion", True, "2026-10-19T09:00:00+00:00"), (check["version"], check["cached"], check["fetched_at"]))
        self.assertNotIn("CORE-SECRET-123", json.dumps(self.store.snapshot()["events"]))


class CoreKeyApiTests(unittest.TestCase):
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

    def state_text(self):
        return urlopen(self.base + "/api/state").read().decode()

    def test_core_key_never_returned_in_state_or_events(self):
        self.assertFalse(json.loads(self.state_text())["pipeline"]["core_key_configured"])
        self.post("pipeline", {"core_api_key": "CORE-SECRET-123"})
        text = self.state_text()
        self.assertNotIn("CORE-SECRET-123", text)
        self.assertTrue(json.loads(text)["pipeline"]["core_key_configured"])
        self.assertEqual("CORE-SECRET-123", self.server.store.snapshot()["preferences"]["core_api_key"])
        self.post("pipeline", {"core_api_key": ""})
        self.assertFalse(json.loads(self.state_text())["pipeline"]["core_key_configured"])

    def test_bad_core_key_rejected(self):
        from urllib.error import HTTPError
        for bad in ("has space", 5, "x" * 300):
            with self.assertRaises(HTTPError):
                self.post("pipeline", {"core_api_key": bad})

    def test_clear_oa_cache_endpoint(self):
        folder = self.server.store.root / "cache" / "oa"
        folder.mkdir(parents=True)
        (folder / "a.json").write_text("{}")
        self.post("oa-cache-clear", {})
        self.assertFalse((folder / "a.json").exists())

    def test_open_only_inside_store_root(self):
        opened = []
        self.server.open_path = opened.append
        store = self.server.store
        folder = store.root / "downloads" / "i1"
        folder.mkdir(parents=True)
        (folder / "My Paper.pdf").write_bytes(b"%PDF-1.4")
        good = store.add("P", "10.1234/p", "website", account_id="default", pdf="downloads/i1/My Paper.pdf")
        self.post("open", {"id": good, "target": "pdf"})
        self.post("open", {"id": good, "target": "folder"})
        self.assertEqual([str((folder / "My Paper.pdf").resolve()), str(folder.resolve())], opened)
        outside = Path(self.temp.name).parent / "outside.pdf"
        outside.write_bytes(b"%PDF-1.4")
        self.addCleanup(outside.unlink)
        bad = store.add("Q", "10.1234/q", "website", account_id="default", pdf="..\\outside.pdf")
        from urllib.error import HTTPError
        with self.assertRaises(HTTPError):
            self.post("open", {"id": bad, "target": "pdf"})
        self.assertEqual(2, len(opened))

    def test_state_has_download_probe_settings(self):
        state = json.loads(self.state_text())
        self.assertEqual((True, 15), (state["download"]["settings"]["probe_enabled"], state["download"]["settings"]["probe_seconds"]))
        self.assertEqual([5, 60], state["download"]["ranges"]["probe_seconds"])


if __name__ == "__main__":
    unittest.main()
