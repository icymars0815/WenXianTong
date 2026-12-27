"""Exercise the normal acquisition entries against fictional PDFs in a temporary library."""
import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf

from ablesci.cli import kytdl
from ablesci.cli.kytdl_client import Client
from ablesci.flow import settings
from ablesci.flow.pipeline import stage_of
from ablesci.papers import local_library
from tests.helpers import URL, start, stop


DOI = "10.1234/fict.archived"
MISSING_DOI = "10.1234/fict.missing"
TITLE = "Fictional citrus extraction in a teaching laboratory"


class LocalAcquisitionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.server = start(folder.name)
        self.addCleanup(stop, self.server)
        self.server.monitor.close()
        self.server.pipeline.close()
        self.assertFalse(self.server.pipeline.thread.is_alive())
        self.store = self.server.store
        self.client = Client(f"http://127.0.0.1:{self.server.server_port}", self.store.root / ".token")

    def record(self, doi=DOI, filename="fixture.pdf", authors=("Alex Wang",), year=2024):
        pdf = self.store.root / "oa" / filename
        pdf.parent.mkdir(exist_ok=True)
        with pymupdf.open() as doc:
            page = doc.new_page()
            page.insert_text((30, 50), TITLE + "\n" + doi)
            doc.save(pdf)
        return dict(id=filename, title=TITLE, source="import", doi=doi, pdf=str(pdf.relative_to(self.store.root)),
                    status="checked", done_via="oa", oa_check=dict(version="acceptedVersion"),
                    metadata_ref=dict(authors=list(authors), year=year),
                    verification=dict(status="identity_match", primary_dois=[doi], sha256=hashlib.sha256(pdf.read_bytes()).hexdigest()))

    def archive(self, **kwargs):
        row = local_library.archive(self.store.root, self.record(**kwargs))
        return local_library.resolve_pdf(self.store.root, row)

    def get(self, source, *flags):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = kytdl.main(["get", str(source), *flags, "--json"], self.client)
        return code, json.loads(stdout.getvalue())

    def run_cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = kytdl.main([*args, "--json"], self.client)
        return code, [json.loads(line) for line in output.getvalue().splitlines()]

    def test_result_and_watch_validate_the_completed_pdf_before_delivery(self):
        record = self.record()
        iid = self.store.add(TITLE, DOI, **{k: v for k, v in record.items() if k not in {"id", "title", "doi", "source"}})
        path = self.store.root / record["pdf"]
        original = path.read_bytes()
        replacement = self.record(doi=MISSING_DOI, filename="other.pdf")
        other = (self.store.root / replacement["pdf"]).read_bytes()
        before = self.store.get(iid)
        for data in (other, b"%PDF- damaged", None):
            with self.subTest(size=len(data) if data else None):
                if data is None:
                    path.unlink()
                else:
                    path.write_bytes(data)
                code, (result,) = self.run_cli("result", iid)
                self.assertNotEqual(0, code)
                self.assertFalse(result["has_pdf"])
                self.assertFalse(result["local_path"])
                self.assertEqual("file_unavailable", result["acquisition"]["code"])
                code, (event, summary) = self.run_cli("watch", iid)
                self.assertEqual((4, "file_unavailable", "needs_attention"), (code, event["status"], summary["event"]))
                self.assertNotIn("path", event)
                self.assertIn("kytdl get", event["next"])
                self.assertEqual({"file_unavailable": 1}, summary["counts"])
                self.assertEqual([iid], summary["needs"])
                self.assertFalse(summary["all_done"])
                self.assertEqual(before, self.store.get(iid))
        path.write_bytes(original)
        code, (event, summary) = self.run_cli("watch", iid)
        self.assertEqual((0, "done", True), (code, event["status"], summary["all_done"]))
        self.assertTrue(path.samefile(event["path"]))

    def test_closed_request_without_a_file_is_not_a_delivery(self):
        iid = self.store.add(TITLE, DOI, source="website", account_id="default", owned=True,
                             website_status="已完结", assist_url=URL)
        code, (event, summary) = self.run_cli("watch", iid)
        self.assertEqual((4, "file_unavailable", False), (code, event["status"], summary["all_done"]))
        self.assertNotIn("path", event)

    def test_single_get_and_oa_hit_return_path_without_online_work_or_queue(self):
        expected = self.archive()
        before = self.store.snapshot()
        with patch.object(self.client, "state", side_effect=AssertionError("state probe")), \
             patch.object(self.server.pipeline, "oa_start", side_effect=AssertionError("OA lookup")):
            code, reply = self.get("https://doi.org/10.1234/FICT.ARCHIVED", "--no-wait")
            self.assertEqual(0, code)
            self.assertIsNone(reply["batch_id"])
            self.assertEqual("acceptedVersion", reply["papers"][0]["version"])
            self.assertEqual(("done", "local_library", str(expected)),
                             tuple(reply["papers"][0][key] for key in ("status", "via", "path")))
            oa = self.client.post("/api/mcp/oa-fetch", {"doi": DOI})
            self.assertEqual((False, str(expected)), (oa["started"], oa["path"]))
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(0, kytdl.main(["get", DOI], self.client))
            self.assertIn(str(expected), stdout.getvalue())
        after = self.store.snapshot()
        self.assertEqual(2, len(after["tasks"]))
        for key in ("items", "batches", "account_metrics"):
            self.assertEqual(before.get(key), after.get(key))

    def test_mixed_batch_queues_only_archive_misses(self):
        path = self.archive()
        listing = self.store.root / "fictional.csv"
        listing.write_text(f"title,doi,authors,year\n{TITLE},{DOI},Alex Wang,2024\nOther fictional paper,{MISSING_DOI},,\n", encoding="utf-8")
        code, reply = self.get(listing, "--no-wait")
        self.assertEqual(0, code)
        self.assertEqual((1, 0, str(path)), (reply["count"], reply["skipped_duplicates"], reply["papers"][0]["path"]))
        self.assertEqual([MISSING_DOI], [i["doi"] for i in self.store.snapshot()["items"]])
        iid = self.store.snapshot()["items"][0]["id"]
        with patch("ablesci.flow.pipeline.oa_fetch.fetch_open_access", return_value=dict(status="not_oa")) as fetch:
            self.server.pipeline.oa_run(iid)
        self.assertEqual(MISSING_DOI, fetch.call_args.args[0])

    def test_wrong_title_for_archive_doi_is_held_even_without_queue_history(self):
        self.archive()
        before = self.store.snapshot()
        with patch("sys.stdin", io.StringIO(f"Title: Unrelated fictional quantum material\nDOI: {DOI}")):
            code, reply = self.get("-")
        self.assertEqual(4, code)
        self.assertEqual("reference_mismatch", reply["papers"][0]["status"])
        self.assertNotIn("path", reply["papers"][0])
        after = self.store.snapshot()
        self.assertIn(reply["task_id"], after["tasks"])
        for key in ("items", "batches", "account_metrics"):
            self.assertEqual(before.get(key), after.get(key))

    def test_no_doi_citation_requires_matching_author_and_year(self):
        path = self.archive()
        self.archive(doi="10.1234/fict.other", filename="other.pdf", authors=("Robin Smith",), year=2024)
        code, reply = self.get(f"Wang, A. (2024). {TITLE}. Fictional Journal.", "--no-wait")
        self.assertEqual(0, code)
        self.assertEqual(str(path), reply["papers"][0]["path"])
        for record in (dict(title=TITLE, authors=["Alex Wang"], year=2025), dict(title=TITLE)):
            response = self.client.post("/api/import", dict(records=[record]))
            self.assertEqual([], response["local_hits"])
            self.assertTrue(response["needs_local_identity"])

    def test_title_only_cannot_inherit_a_completed_legacy_queue_pdf(self):
        record = self.record()
        self.store.add(TITLE, DOI, **{k: v for k, v in record.items() if k not in {"id", "title", "doi", "source"}})
        code, reply = self.get(TITLE)
        self.assertEqual(4, code)
        self.assertEqual("needs_reference", reply["papers"][0]["status"])
        self.assertNotIn("path", reply["papers"][0])
        self.assertTrue(any("kytdl library find" in hint for hint in reply["next"]))

    def test_corrupt_archive_falls_through_and_keeps_prior_paid_history(self):
        archived = self.archive()
        archived.write_bytes(b"corrupted fixture")
        old_id = self.store.add(TITLE, DOI, source="website", account_id="default", owned=True,
                                website_status="已完结", assist_url=URL, request_confirmed=True, request_reward=80,
                                publish_action=dict(status="confirmed"), pdf="downloads/missing.pdf")
        old = self.store.get(old_id)
        imported = self.client.post("/api/import", {"text": DOI})
        self.assertEqual([], imported["local_hits"])
        new_id, = imported["item_ids"]
        self.assertNotEqual(old_id, new_id)
        self.assertEqual(old, self.store.get(old_id))
        self.assertEqual([old_id], self.store.get(new_id)["recovery_of"])
        self.assertFalse(self.store.get(new_id)["request_confirmed"])
        with patch("ablesci.flow.pipeline.fetch_metadata", return_value=None), \
             patch("ablesci.flow.pipeline.oa_fetch.fetch_open_access", return_value=dict(status="not_oa")) as fetch:
            self.server.pipeline.oa_run(new_id)
        self.assertEqual(DOI, fetch.call_args.args[0])
        self.assertEqual(b"corrupted fixture", archived.read_bytes())
        repeated = self.client.post("/api/import", {"text": DOI})
        self.assertEqual([new_id], repeated["existing_item_ids"])
        self.assertEqual([], repeated["item_ids"])

    def test_recovery_never_reuses_automatic_spending_permission(self):
        prior_id = self.store.add(TITLE, DOI, source="website", website_status="已完结",
                                  owned=True, assist_url=URL, request_confirmed=True)
        reply = self.client.post("/api/import", {"text": DOI + "\n" + MISSING_DOI})
        recovery_id, normal_id = reply["item_ids"]
        for iid in reply["item_ids"]:
            self.store.update(iid, oa_check=dict(status="not_oa"))
        self.server.pipeline.screen_step()
        self.store.update_preferences(smart_mode=True, smart_rules=settings.SMART_RULES,
                                      mcp_website_actions=True, mcp_actions_account="default",
                                      smart_config=dict(auto_confirm_max=20, auto_confirm_since="2000-01-01T00:00:00+08:00"))
        self.store.mutate(lambda data: data["items"].remove(next(i for i in data["items"] if i["id"] == prior_id)))
        self.assertEqual([normal_id], self.server.pipeline.ai_auto_confirm())
        self.assertFalse(self.store.get(recovery_id)["request_confirmed"])

    def test_missing_archive_is_repaired_from_verified_completed_queue_pdf(self):
        record = self.record()
        iid = self.store.add(TITLE, DOI, **{k: v for k, v in record.items() if k not in {"id", "title", "doi", "source"}})
        row = local_library.archive(self.store.root, self.store.get(iid))
        archived = local_library.resolve_pdf(self.store.root, row)
        archived.unlink()
        code, reply = self.get(DOI)
        self.assertEqual((0, str(archived)), (code, reply["papers"][0]["path"]))
        self.assertTrue(archived.is_file())
        self.assertEqual([iid], [item["id"] for item in self.store.snapshot()["items"]])

    def test_late_hit_for_queued_item_bypasses_metadata_and_oa(self):
        imported = self.client.post("/api/import", {"text": DOI})
        iid, = imported["item_ids"]
        archived = self.archive()
        with patch.object(self.server.pipeline, "fill_from_metadata", side_effect=AssertionError("metadata lookup")), \
             patch("ablesci.flow.pipeline.oa_fetch.fetch_open_access", side_effect=AssertionError("OA lookup")):
            self.server.pipeline.oa_run(iid)
        self.assertEqual("done", stage_of(self.store.get(iid)))
        result = self.client.post("/api/mcp/result", {"id": iid})
        self.assertEqual((str(archived), "local_library"), (result["local_path"], result["via"]))
        self.assertEqual("acceptedVersion", result["version"])
        self.store.update_preferences(smart_mode=True, smart_rules=settings.SMART_RULES,
                                      mcp_website_actions=True, mcp_actions_account="default")
        self.server.monitor.scan([self.store.get(iid)])
        inbox = self.client.post("/api/mcp/inbox", {})["entries"]
        self.assertTrue(any(entry["item_id"] == iid and entry["title"] == "已取得本地归档" for entry in inbox))


if __name__ == "__main__":
    unittest.main()
