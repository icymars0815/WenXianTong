"""Library CLI through the loopback service, with fictional PDFs and simulated remote searches."""
import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pymupdf

from ablesci.cli import kytdl
from ablesci.cli.kytdl_client import ApiError, Client, DEFAULT_BASE, ServiceDown, TOKEN_PATH
from ablesci.flow.core import verify_pdf
from tests.helpers import start, stop


DOI = "10.1234/local-library-fictional"
TITLE = "Fictional research article about citrus flavonoids and food chemistry"


class LibraryCliTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="fictional-literature-library-")
        self.addCleanup(temp.cleanup)
        work = temp.name
        self.root = Path(work)
        self.library = self.root / "literature"
        self.server = start(work, session=False)
        self.addCleanup(stop, self.server)
        self.client = Client(f"http://127.0.0.1:{self.server.server_port}", self.root / ".token")

    def cli(self, *args, as_json=True):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = kytdl.main([*args, "--json"] if as_json else args, self.client)
        return code, json.loads(out.getvalue()) if as_json else out.getvalue()

    def create_historical_pdf(self):
        relative = Path("oa") / "historical-fictional.pdf"
        source = self.root / relative
        source.parent.mkdir(exist_ok=True)
        with pymupdf.open() as doc:
            doc.new_page().insert_text((50, 50), f"{TITLE}\nFictional A. Researcher\n{DOI}")
            doc.save(source)
        verification = verify_pdf(source, TITLE, DOI)
        self.assertEqual("identity_match", verification["status"])
        self.server.store.add(TITLE, DOI, pdf=str(relative), status="checked", done_via="oa", verification=verification,
                              metadata_ref=dict(title=TITLE, doi=DOI, year=2024, authors=["Fictional A. Researcher"],
                                                journal="Fictional Food Journal"))
        return source

    def test_preview_copies_nothing_and_apply_is_idempotent(self):
        source = self.create_historical_pdf()
        original = source.read_bytes()
        before = self.server.store.snapshot()
        code, report = self.cli("library", "backfill")
        self.assertEqual((0, "dry_run", {"would_archive": 1}), (code, report["mode"], report["counts"]))
        self.assertFalse(self.library.exists())
        self.assertEqual(before, self.server.store.snapshot())

        code, report = self.cli("library", "backfill", "--apply")
        self.assertEqual((0, "apply", {"archived": 1}), (code, report["mode"], report["counts"]))
        absolute = Path(report["records"][0]["pdf_absolute_path"])
        self.assertEqual(original, absolute.read_bytes())
        listing = self.library / "list.csv"
        csv_before = listing.read_bytes()

        code, report = self.cli("library", "backfill", "--apply")
        self.assertEqual((0, {"already_archived": 1}), (code, report["counts"]))
        self.assertEqual(csv_before, listing.read_bytes())
        self.assertEqual(original, source.read_bytes())
        self.assertEqual(before, self.server.store.snapshot())

    def test_find_keeps_missing_and_changed_records_distinct(self):
        self.create_historical_pdf()
        self.assertEqual(0, self.cli("library", "backfill", "--apply")[0])
        code, result = self.cli("library", "find", "https://doi.org/" + DOI.upper())
        row = result["records"][0]
        self.assertEqual((0, True, "available"), (code, result["found"], row["file_status"]))
        absolute = Path(row["pdf_absolute_path"])
        _, plain = self.cli("library", "find", "--title", "citrus flavonoids", "--year", "2024", as_json=False)
        self.assertIn(str(absolute), plain)
        _, result = self.cli("library", "find", "--doi", "10.1234/unrelated-fictional")
        self.assertFalse(result["found"])

        absolute.unlink()
        _, result = self.cli("library", "find", DOI)
        self.assertEqual("missing", result["records"][0]["file_status"])
        _, report = self.cli("library", "backfill", "--dry-run")
        self.assertEqual({"would_restore": 1}, report["counts"])
        self.assertFalse(absolute.exists())
        _, report = self.cli("library", "backfill", "--apply")
        self.assertEqual({"restored": 1}, report["counts"])

        absolute.write_bytes(b"changed historical PDF")
        _, result = self.cli("library", "find", DOI)
        self.assertEqual("changed", result["records"][0]["file_status"])
        code, report = self.cli("library", "backfill", "--apply")
        self.assertEqual((1, {"conflict": 1}), (code, report["counts"]))
        self.assertEqual(b"changed historical PDF", absolute.read_bytes())

    def test_remote_results_are_annotated_without_import_or_index_writes(self):
        self.create_historical_pdf()
        self.assertEqual(0, self.cli("library", "backfill", "--apply")[0])
        listing = self.library / "list.csv"
        original = listing.read_bytes()
        before = self.server.store.snapshot()
        for source, call in (("openalex", "search_works"), ("pubmed", "search_pubmed")):
            reply = dict(total=7, next_cursor="next", records=[dict(doi=DOI, title=TITLE), dict(doi="", title=TITLE),
                                                               dict(doi=DOI, title="Unrelated fictional clinical trial")])
            with self.subTest(source=source), patch(f"ablesci.papers.literature_search.{call}", return_value=reply):
                code, result = self.cli("search", "fictional", "--source", source)
            self.assertEqual((0, 7, "next", "ready"), (code, result["total"], result["next_cursor"], result["local_status"]))
            hit, no_doi, contrary_title = result["records"]
            self.assertTrue(hit["in_local_library"])
            self.assertTrue(Path(hit["local_hit"]["pdf_absolute_path"]).is_file())
            self.assertFalse(no_doi["in_local_library"])
            self.assertIsNone(no_doi["local_hit"])
            self.assertFalse(contrary_title["in_local_library"])
        self.assertEqual(before, self.server.store.snapshot())
        self.assertEqual(original, listing.read_bytes())

        listing.write_text("invalid header", encoding="utf-8")
        with patch("ablesci.papers.literature_search.search_works", return_value=dict(records=[dict(doi=DOI, title=TITLE)])):
            code, result = self.cli("search", "fictional")
        self.assertEqual((0, "unavailable"), (code, result["local_status"]))
        self.assertIsNone(result["records"][0]["in_local_library"])

    def test_empty_library_stays_uncreated_and_apply_requires_a_boolean(self):
        code, result = self.cli("library", "find", DOI)
        self.assertEqual((0, False, []), (code, result["found"], result["records"]))
        with self.assertRaises(ApiError):
            self.client.post("/api/library/backfill", {"apply": "true"})
        with self.assertRaises(ApiError):
            self.client.post("/api/library/find", {"limit": True})
        self.assertFalse(self.library.exists())

    def test_backfill_skips_unverified_historical_pdf(self):
        source = self.create_historical_pdf()
        item = self.server.store.snapshot()["items"][0]
        self.server.store.update(item["id"], verification=dict(item["verification"], status="review"))
        code, report = self.cli("library", "backfill", "--apply")
        self.assertEqual((0, {"skipped": 1}), (code, report["counts"]))
        self.assertTrue(source.is_file())
        self.assertFalse(self.library.exists())

    def test_backfill_reports_distinct_files_with_same_doi_in_preview_and_apply(self):
        original = self.create_historical_pdf()
        second = original.with_name("other-edition.pdf")
        with pymupdf.open(original) as doc:
            doc.new_page().insert_text((50, 50), "A different fictional edition")
            doc.save(second)
        self.server.store.add(TITLE, DOI, account_id="second-account", pdf=str(second.relative_to(self.root)),
                              status="checked", done_via="oa", verification=verify_pdf(second, TITLE, DOI))
        for flag, expected in (("--dry-run", "would_archive"), ("--apply", "archived"), ("--apply", "already_archived")):
            code, result = self.cli("library", "backfill", flag)
            self.assertEqual((1, {expected: 1, "conflict": 1}), (code, result["counts"]))
        self.assertEqual(1, len(list(self.library.rglob("*.pdf"))))

    def test_only_the_default_service_is_started_if_unreachable(self):
        for base, token, expected in ((DEFAULT_BASE, TOKEN_PATH, 0), (self.client.base, self.client.token_path, 2)):
            client = Client(base, token)
            with self.subTest(base=base), patch.object(client, "health", side_effect=[ServiceDown(), {"ok": True}]), \
                    patch.object(client, "post", return_value={"ok": True}) as post, \
                    patch.object(kytdl, "ROOT", self.root), patch.object(kytdl.time, "sleep"), \
                    patch.object(kytdl.subprocess, "Popen") as start_service, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(expected, kytdl.main(["library", "find", DOI, "--json"], client))
                self.assertEqual(expected == 0, start_service.called)
                self.assertEqual(int(expected == 0), post.call_count)

    def test_lost_library_response_never_replays_the_post(self):
        with patch.object(self.client, "post", side_effect=ServiceDown()) as post:
            self.assertEqual(2, self.cli("library", "find", DOI)[0])
            self.assertEqual(1, post.call_count)
