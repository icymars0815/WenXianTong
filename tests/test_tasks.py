"""Fictional references, temp queue + PDFs, and the authenticated loopback API only."""
import contextlib
import io
import json
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from ablesci.cli import kytdl
from ablesci.cli.kytdl_client import Client
from ablesci.flow import intake, settings, task_budget, tasks
from ablesci.flow.core import Store, now
from ablesci.flow.pipeline import oa_auto_keep_ok
from ablesci.papers import local_library, oa_fetch, pdf_review
from ablesci.papers.paste_parser import parse_references
from ablesci.website.download_policy import RULES_VERSION
from tests.helpers import start, stop, add_batch
from tests.test_ai_takeover import takeover
from tests.test_markdown_software_audit import DOI, TITLE, META, FRONT, pdf


class TaskTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.server = start(self.base / "db", permission=True)
        self.addCleanup(stop, self.server)
        self.store, self.pipeline = self.server.store, self.server.pipeline
        self.server.monitor.close()
        self.pipeline.close()
        self.assertFalse(self.pipeline.thread.is_alive())
        self.client = Client(f"http://127.0.0.1:{self.server.server_port}", self.store.root / ".token")

    def cli(self, *args, code=0):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = kytdl.main([*args, "--json"], self.client)
        obj = json.loads(buf.getvalue())
        self.assertEqual(code, result, obj.get("error"))
        return obj

    def ready(self, **fields):
        tid = tasks.create(self.store, "default", dict(text="10.1234/alpha\n10.1234/beta", **fields))
        items = self.store.snapshot()["tasks"][tid]["item_ids"]
        for iid in items:
            self.store.update(iid, oa_check=dict(status="not_oa"))
        intake.mark(self.store, tid, "default", screening_done_at=now())
        return tid, *items

    def archived(self, iid=None, text=FRONT):
        path = self.store.root / "oa" / "sample.pdf"
        path.parent.mkdir(exist_ok=True)
        pdf(path, text=text, pages=4)
        v = pdf_review.verify_via_markdown(path, TITLE, DOI, self.store.root, META)
        iid = iid or self.store.add(TITLE, DOI, account_id="default")
        self.store.update(iid, status="checked", done_via="oa", verification=v, pdf="oa/sample.pdf",
                          title=TITLE, year=2024, authors=META["authors"], oa_check={"version": "publishedVersion"})
        self.assertTrue(local_library.archive(self.store.root, self.store.get(iid)))
        return path, iid

    def test_mixed_rows_local_mode_export_and_reopen(self):
        source, original = self.archived()
        table = self.base / "fiction.csv"
        table.write_text("doi,title,year,authors,journal\n" + DOI + ",,2024,,\n" + DOI + ",,2024,,\n" + DOI
                         + ",Other invented title,,,\n10.1234/fiction,=SUM(1),2020,Bob,Test & Co\nbad,,,,\n",
                         encoding="utf-8")
        folder = self.base / "交付"
        reply = self.cli("task", "create", str(table), "--mode", "local", "--output", str(folder), code=4)
        tid = reply["task_id"]
        self.assertEqual((5, 2, 1), (reply["total"], reply["done"], reply["pdf_count"]))
        self.assertEqual([original], [i["id"] for i in self.store.snapshot()["items"]])
        self.assertEqual(["done", "done", "reference_mismatch", "local_miss", "needs_reference"],
                         [p["status"] for p in reply["papers"]])
        self.assertEqual(1, reply["papers"][1]["duplicate_of"])
        self.assertEqual(4, reply["papers"][0]["completeness"]["rendered"])
        self.assertNotIn("tasks", self.client.state())
        self.assertEqual([], tasks.handle(self.store, "other", self.pipeline, dict(action="list"))["tasks"])
        with self.assertRaises(ValueError):
            tasks.refresh(self.store, "other", tid)
        restored = Store(self.store.root)
        self.assertEqual(2, tasks.refresh(restored, "default", tid)["done"])
        files = list((folder / "文献PDF").glob("*.pdf"))
        self.assertEqual(1, len(files))
        self.assertIn("001 - Smith - 2024", files[0].name)
        self.assertEqual(source.read_bytes(), files[0].read_bytes())
        for name, expected in (("文献清单", 6), ("尚未获取的文献", 4)):
            with zipfile.ZipFile(folder / (name + ".xlsx")) as z:
                self.assertIsNone(z.testzip())
                root = ET.fromstring(z.read("xl/worksheets/sheet1.xml"))
                self.assertEqual(expected, len(root.findall(".//{*}row")))
                self.assertEqual([], root.findall(".//{*}f"))
                self.assertIn("=SUM(1)", list(root.itertext()))
        for name in ("references.bib", "references.ris"):
            text = (folder / name).read_text(encoding="utf-8")
            self.assertEqual(1, text.count(DOI))
            self.assertNotIn("Other invented title", text)
            self.assertEqual(2, len(parse_references(text)))
        self.assertEqual(2, len(self.cli("task", "review", tid, code=4)["papers"]))

    def test_late_delivery_updates_all_projects_while_protecting_user_edits(self):
        a = self.cli("task", "create", DOI, "--name", "A")
        b = self.cli("get", DOI, "--name", "B", "--no-wait")
        self.assertEqual("existing", b["papers"][0]["origin"])
        self.assertIsNone(b["batch_id"])
        self.assertEqual(1, len(self.store.snapshot()["items"]))
        source, iid = self.archived(a["papers"][0]["id"])
        tasks.background(self.store, "default", self.pipeline.notifier)
        for task in (a, b):
            folder = Path(task["output"])
            manifest = json.loads((folder / "manifest.json").read_text("utf8"))
            self.assertEqual(1, manifest["done"])
            self.assertEqual(source.read_bytes(), (folder / manifest["papers"][0]["pdf"]).read_bytes())
        self.assertTrue(self.pipeline.notifier.inbox())
        report = Path(a["output"]) / "下载报告.md"
        report.write_text("user notes", encoding="utf8")
        error = self.cli("task", "export", a["task_id"], code=1)
        self.assertIn("已被修改", error["error"])
        self.assertEqual("user notes", report.read_text(encoding="utf8"))
        self.assertTrue(source.exists())
        self.assertEqual(1, self.cli("task", "status", b["task_id"])["done"])

    def test_free_mode_never_publishes_and_only_retries_failed_lookups(self):
        tid, a, b = self.ready(mode="free")
        self.store.update_preferences(**takeover(auto=10))
        self.assertEqual([], self.pipeline.ai_auto_confirm())
        with self.assertRaises(ValueError):
            intake.confirm(self.store, tid, [a], {}, 500, True, "default")
        with self.assertRaisesRegex(Exception, "免费"):
            self.server.agent.reserve_publication(a, "default", 10, "", {}, 500)
        self.store.update(b, oa_check={"status": "needs_human"})
        reply = self.cli("task", "resume", tid, code=4)
        self.assertEqual([a], reply["retried"])
        self.assertEqual("needs_human", self.store.get(b)["oa_check"]["status"])
        self.assertEqual(a, intake.next_screening(self.store, oa_first=False))
        self.assertFalse(self.store.get(a)["request_confirmed"])

    def test_ledger_lifetime_pending_and_restarts(self):
        tid, a, b = self.ready(budget=12, max_reward=10)
        with self.assertRaisesRegex(ValueError, "预算"):
            intake.prepare_confirm(self.store, tid, [a, b], {}, 500, "default")
        with self.assertRaisesRegex(ValueError, "单篇"):
            intake.confirm(self.store, tid, [a], {a: 20}, 500, True, "default")
        self.store.update_preferences(**takeover(auto=10))
        self.assertEqual([a], self.pipeline.ai_auto_confirm())
        self.assertFalse(self.store.get(b)["request_confirmed"])
        with self.assertRaisesRegex(ValueError, "预算"):
            intake.prepare_confirm(self.store, tid, [b], {}, 500, "default")
        self.server.agent.reserve_publication(a, "default", 10, "", {}, 500)
        query = self.cli("task", "status", tid, code=4)
        self.assertEqual((10, 2), (query["budget"]["pending"], query["budget"]["remaining"]))
        restored = Store(self.store.root)
        data = restored.snapshot()
        self.assertIn("预算", settings.reserve_spend(data, "default", "publish:" + b, 10,
                                                 datetime.now().astimezone() + timedelta(days=1)))
        self.assertTrue(settings.resolve_spend(data, "default", "publish:" + a, charged=True))
        self.assertFalse(settings.resolve_spend(data, "default", "publish:" + a, charged=True))
        key = f"highspeed:{a}:123"
        self.assertFalse(settings.reserve_spend(data, "default", key, 2))
        self.assertFalse(settings.reserve_spend(data, "default", key, 2, reuse=True))
        ledger = task_budget.ledger(data, data["tasks"][tid])
        self.assertEqual((10, 2, 0), (ledger["spent"], ledger["pending"], ledger["remaining"]))
        self.assertTrue(settings.resolve_spend(data, "default", key, charged=False))
        self.assertEqual(2, task_budget.ledger(data, data["tasks"][tid])["remaining"])
        self.cli("task", "budget", tid, "--budget", "30", code=1)
        self.cli("task", "budget", tid, "--budget", "5", "--confirmed", code=1)
        changed = self.cli("task", "budget", tid, "--budget", "30", "--confirmed", code=4)
        self.assertEqual(30, changed["budget"]["limit"])
        self.assertFalse(self.store.get(b)["request_confirmed"])

    def test_paid_download_switch_and_global_daily_cap_survive_task_options(self):
        tid, a, b = self.ready(no_paid_download=True, budget=200)
        self.store.update_preferences(rules_version=RULES_VERSION, **takeover(auto=10))
        with self.assertRaisesRegex(ValueError, "禁用"):
            self.server.agent.start_highspeed_attempt(a, "fiction", 0, 100)
        self.assertEqual("task_budget", self.store.get(a)["spending_wait"]["kind"])
        self.assertFalse(self.pipeline.resume_spending_waits())
        settings.record_spend(self.store, "default", 200)
        self.assertIn("每日上限", settings.reserve_spend(self.store.snapshot(), "default", "publish:" + b, 10))

    def test_confirmation_changed_title_amount_selection_and_restart_are_refused(self):
        a, b = add_batch(self.server, 2)
        self.cli("confirm", "B1", "--confirmed", code=1)
        self.cli("confirm", "B1")
        self.store.update(a, request_reward=20)
        self.assertIn("重新预览", self.cli("confirm", "B1", "--confirmed", code=1)["error"])
        self.cli("confirm", "B1")
        self.store.update(a, title="New fictional title")
        self.cli("confirm", "B1", "--confirmed", code=1)
        self.cli("confirm", "B1")
        self.cli("confirm", "B1", "--ids", b, "--confirmed", code=1)
        self.assertFalse(any(self.store.get(i)["request_confirmed"] for i in (a, b)))
        preview = self.cli("confirm", "B1", "--ids", a)
        self.assertEqual(20, self.cli("confirm", "B1", "--ids", a, "--preview-id", preview["preview_id"], "--confirmed")["estimated_points"])

    def test_inbox_ack_cannot_swallow_other_pages_or_new_results(self):
        notifier = self.pipeline.notifier
        for i in range(211):
            notifier.to_inbox("oa_ok", str(i), "done", f"entry {i:04}")
        page = self.cli("inbox", "--limit", "30")
        self.assertEqual((211, 182), (page["unread"], page["next_before"]))
        notifier.to_inbox("oa_ok", "later", "done", "later")
        ack = self.cli("inbox", "--ack")
        self.assertEqual((30, 182), (ack["acknowledged"], ack["unread"]))
        older = self.cli("inbox", "--before", "182")
        self.assertEqual(181, older["results"][-1]["seq"])
        self.assertEqual(2, self.cli("inbox", "--ack-seq", "1,2")["acknowledged"])
        result = self.server.mcp_api.handle("inbox", {"ack": True})
        self.assertEqual((100, 80), (result["acknowledged"], result["unread"]))

    def test_different_previews_require_the_displayed_receipt(self):
        a, b = add_batch(self.server, 2)
        first = self.cli("confirm", "B1", "--ids", a)
        second = self.cli("confirm", "B1", "--ids", b)
        self.assertNotEqual(first["preview_id"], second["preview_id"])
        self.cli("confirm", "B1", "--ids", b, "--confirmed", code=1)
        self.cli("confirm", "B1", "--ids", b, "--confirmed", "--preview-id", first["preview_id"], code=1)
        self.cli("confirm", "B1", "--ids", b, "--confirmed", "--preview-id", second["preview_id"])
        self.assertFalse(self.store.get(a)["request_confirmed"])
        self.assertTrue(self.store.get(b)["request_confirmed"])

    def test_confirmation_revalidates_identity_at_commit(self):
        a, b = add_batch(self.server, 2)
        api = self.server.mcp_api
        preview = api.do_confirm_preview(dict(batch_id="B1"))
        self.store.update(a, doi="10.1234/changed")
        with self.assertRaisesRegex(ValueError, "重新预览"):
            api.do_confirm(dict(batch_id="B1", confirm_token=preview["confirm_token"], confirmed=True))
        self.assertFalse(self.store.get(b)["request_confirmed"])

    def test_transient_failure_is_retried_with_backoff_and_rate_limits_are_held(self):
        tid = tasks.create(self.store, "default", dict(text="10.1234/test\n10.1234/limited"))
        a, b = self.store.snapshot()["tasks"][tid]["item_ids"]
        self.store.update_preferences(**takeover(auto=10))
        with patch.object(self.pipeline, "fill_from_metadata", return_value=None), \
                patch.object(self.pipeline, "zotero_check"), \
                patch.object(oa_fetch, "fetch_open_access", side_effect=[
                    dict(status="failed", attempts=[dict(status=503)]),
                    dict(status="failed", attempts=[dict(status=429)]),
                    dict(status="failed", attempts=[dict(status=503)]),
                    dict(status="failed", attempts=[dict(status=503)])]) as fetch:
            self.pipeline.oa_run(a)
            self.assertTrue(self.store.get(a)["oa_check"]["retry_at"])
            self.assertEqual(b, intake.next_screening(self.store))
            self.pipeline.oa_run(b)
            self.assertNotIn("retry_at", self.store.get(b)["oa_check"])
            self.assertIsNone(intake.next_screening(self.store))
            self.assertIsNone(intake.find_batch(self.store, tid)["screening_done_at"])
            self.store.update(a, oa_check=dict(self.store.get(a)["oa_check"], retry_at="2001-01-01T00:00:00+08:00"))
            self.assertEqual(a, intake.next_screening(self.store))
            self.pipeline.oa_run(a)
            self.assertIsNone(fetch.call_args.kwargs["cache_root"])
            self.assertEqual(2, self.store.get(a)["oa_check"]["retry_count"])
            self.assertIsNone(intake.next_screening(self.store))
            self.store.update(a, oa_check=dict(self.store.get(a)["oa_check"], retry_at="2001-01-01T00:00:00+08:00"))
            self.assertEqual(a, intake.next_screening(self.store))
            self.pipeline.oa_run(a)
            self.assertNotIn("retry_at", self.store.get(a)["oa_check"])
            self.assertIsNone(intake.next_screening(self.store))
            self.assertIsNotNone(intake.find_batch(self.store, tid)["screening_done_at"])
            self.assertEqual([], self.pipeline.ai_auto_confirm())
            self.assertEqual(2, self.cli("task", "review", tid, code=4)["needs_action"])

    def test_task_file_recheck_after_external_change(self):
        source, _ = self.archived()
        result = self.cli("task", "create", DOI, "--mode", "local")
        copy = Path(result["output"]) / result["papers"][0]["pdf"]
        archived = local_library.resolve_pdf(self.store.root, local_library.lookup(self.store.root, DOI))
        archived.write_bytes(b"changed")
        fresh = self.cli("task", "export", result["task_id"], code=4)
        self.assertEqual({"file_unavailable": 1}, fresh["counts"])
        self.assertEqual(copy.read_bytes(), source.read_bytes())

    def test_duplicate_doi_only_and_unparsed_lines_round_trip(self):
        text = "10.1234/foo\n???\n10.1234/foo\n10.1234/bar"
        report = self.cli("task", "create", text, code=4)
        self.assertEqual(4, report["total"])
        self.assertEqual(1, report["papers"][2]["duplicate_of"])
        self.assertEqual(2, len(self.store.snapshot()["items"]))
        self.assertEqual("???", report["papers"][1]["original"])
        self.assertEqual(report["task_id"], self.cli("task", "list")["tasks"][0]["task_id"])

    def test_invalid_output_or_budget_never_creates_queue_rows(self):
        self.cli("task", "create", DOI, "--output", str(self.base), code=1)
        self.cli("task", "create", DOI, "--budget", "-1", code=1)
        self.assertEqual([], self.store.snapshot()["items"])


class FileChecks(unittest.TestCase):
    def test_preview_missing_pages_and_broken_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            for phrase, flag in (("Preview only", "preview"), ("Page 1 of 10", "missing_pages")):
                path = Path(tmp) / (flag + ".pdf")
                pdf(path, FRONT + "\n" + phrase)
                v = pdf_review.verify_via_markdown(path, TITLE, DOI, tmp, META)
                self.assertIn(flag, v["review_blockers"])
                self.assertEqual("identity_match", v["identity_status"])
                self.assertFalse(oa_auto_keep_ok(dict(id="p", doi=DOI, source="import", status="oa_review", pdf=path.name, verification=v)))
                path.write_bytes(b"not a PDF")
                self.assertEqual(["unreadable_pdf"], pdf_review.inspect_pages(path, v["sha256"])["flags"])

    def test_published_pdf_gets_priority_with_fallbacks_retained(self):
        options = [{"url": "https://fiction.invalid/" + name, "version": name, "source": "fake"}
                   for name in ("acceptedVersion", "publishedVersion")]
        with patch.object(oa_fetch, "download_oa", side_effect=RuntimeError("captured")) as grab:
            with self.assertRaisesRegex(RuntimeError, "captured"):
                oa_fetch.fetch_open_access(DOI, "unused.pdf", candidates=options, prefer_published=True)
        self.assertEqual(["publishedVersion", "acceptedVersion"], [c["version"] for c in grab.call_args.args[0]])
