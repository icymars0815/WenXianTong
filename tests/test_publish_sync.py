"""An explicit site refusal requires checking the entire account listing before publishing again."""
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from ablesci.flow.core import Store
from ablesci.flow.pipeline import account_publish_gate
from ablesci.website.agent_account import ASSIST_PAGINATION
from ablesci.website.agent_common import BASE
from ablesci.website.browser_agent import BrowserAgent


class PublishGateListingTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.agent = BrowserAgent.__new__(BrowserAgent)
        self.agent.accounts = SimpleNamespace(active_id="default")
        self.agent.store = self.store
        self.agent.stop = threading.Event()
        self.agent.read_points = Mock(return_value=600)
        self.agent.goto = Mock(side_effect=self.open_page)
        self.first = BASE + "/my/assist-my"
        self.second = self.first + "?page=2"
        self.pages = {self.first: ("A", "求助中", ["?page=2"]), self.second: ("B", "待确认", ["?page=1"])}
        self.store.update_account("default", site_gate="2020-01-01T00:00:00+00:00")

    def open_page(self, url):
        url = self.first if url == "/my/assist-my" else url
        ident, state, links = self.pages[url]
        row = Mock()
        anchor = Mock()
        anchor.count.return_value = 1
        anchor.first.get_attribute.return_value = "/assist/detail?id=" + ident
        anchor.first.inner_text.return_value = "Fictional study " + ident
        cells = Mock()
        cells.last.inner_text.return_value = state
        row.locator.side_effect = {"td": cells, 'a[href*="/assist/detail?id="]': anchor}.__getitem__
        nav = [Mock(is_visible=Mock(return_value=True), get_attribute=Mock(return_value=href)) for href in links]
        page = Mock(url=url)
        page.locator.side_effect = {"table": Mock(), "table tr": Mock(all=Mock(return_value=[row])),
                                    ASSIST_PAGINATION: Mock(all=Mock(return_value=nav))}.__getitem__
        self.agent.page = page

    def test_answer_on_second_page_then_resolved_and_back_link_does_not_loop(self):
        self.agent.sync(None)
        snap = self.store.snapshot()
        gate = account_publish_gate(snap, "default")
        self.assertEqual("Fictional study B", self.store.get(gate["item_id"])["title"])
        self.assertEqual([("/my/assist-my",), (self.second,)], [c.args for c in self.agent.goto.call_args_list])
        self.pages[self.second] = ("B", "已采纳", ["?page=1"])
        self.agent.sync(None)
        self.assertFalse(account_publish_gate(self.store.snapshot(), "default")["blocked"])

    def test_regular_sync_follows_moving_answers_and_pauses_on_timeout(self):
        self.store.update_account("default", site_gate=None)
        self.agent.sync(None)
        first = self.store.snapshot()["items"]
        self.assertEqual(2, len(first))
        self.assertTrue(account_publish_gate(self.store.snapshot(), "default")["blocked"])
        self.pages[self.first] = ("B", "已采纳", ["?page=2"])
        self.pages[self.second] = ("A", "求助中", ["?page=1"])
        self.agent.sync(None)
        self.assertFalse(account_publish_gate(self.store.snapshot(), "default")["blocked"])
        self.agent.goto.side_effect = lambda url: self.open_page(url) if url != self.second else self.fail_page()
        self.agent.sync(None)
        self.assertIn("分页", account_publish_gate(self.store.snapshot(), "default")["reason"])
        self.agent.goto.side_effect = self.open_page
        self.pages[self.second] = ("A", "待确认", ["?page=1"])
        self.agent.sync(None)
        gate = account_publish_gate(self.store.snapshot(), "default")
        self.assertEqual("Fictional study A", self.store.get(gate["item_id"])["title"])
        self.assertEqual(2, len(self.store.snapshot()["items"]))

    def fail_page(self):
        raise TimeoutError("fixture page")

    def test_foreign_filtered_and_javascript_links_do_not_clear_a_site_refusal(self):
        for url in ("https://fictional.invalid/my/assist-my?page=2", "?page=2&filter=closed", "javascript:void(0)"):
            with self.subTest(url=url):
                self.pages[self.first] = ("A", "求助中", [url])
                self.agent.goto.reset_mock()
                self.agent.sync(None)
                self.agent.goto.assert_called_once_with("/my/assist-my")
                self.assertTrue(account_publish_gate(self.store.snapshot(), "default")["blocked"])
