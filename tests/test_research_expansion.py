"""Offline tests over synthetic scans, invented citation graphs and resumable search pages."""
import csv
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pymupdf

from ablesci.papers import discovery, page_analysis, screening
from ablesci.papers.research_store import workspace
from tests import test_research as base


DOI, TITLE = base.DOI, base.TITLE


def scan():
    with pymupdf.open() as doc:
        p = doc.new_page(width=560, height=600)
        p.insert_text((30, 60), "FICTIONAL SCAN REPORT", fontsize=23)
        p.insert_text((30, 110), "中文测试  扫描文献", fontname="china-s", fontsize=22)
        p.insert_text((30, 150), "Fictional control group. Recovery after testing.", fontsize=18)
        rows = [["Group", "Score (units)", "Duration"], ["Alpha", "17.5", "6 days"],
                ["Beta", "22.0", "9 days"], ["Gamma", "16.3", "8 days"]]
        for n in range(5):
            p.draw_line((25, 210+n*58), (535, 210+n*58), width=1)
        for x in (25, 195, 365, 535):
            p.draw_line((x, 210), (x, 442), width=1)
        for n, row in enumerate(rows):
            for j, item in enumerate(row):
                p.insert_text((46+j*170, 247+n*58), item, fontsize=19)
        return p.get_pixmap(matrix=pymupdf.Matrix(2.5, 2.5)).tobytes("png")


def paper(path, doi=DOI, title=TITLE):
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_textbox((40, 40, 550, 760), base.FRONT.replace(DOI, doi).replace(TITLE, title), fontsize=10)
        page = doc.new_page(width=560, height=600)
        page.insert_image(page.rect, stream=scan())
        for offset in (0, 3):
            page = doc.new_page(width=560, height=600)
            page.insert_text((28, 42), "Fictional appendix. Repeated measurement in an invented table.", fontsize=14)
            for n in range(6):
                page.draw_line((25, 80+n*60), (535, 80+n*60))
            for x in (25, 195, 365, 535):
                page.draw_line((x, 140 if x == 365 else 80), (x, 380))
            page.insert_text((48, 118), "Study", fontsize=17)
            page.insert_text((258, 118), "Measurements", fontsize=17)
            for n, values in enumerate([["Group", "Initial", "Final"]] +
                                       [[f"Group {i}", str(10 + i), str(20 + i)] for i in range(1+offset, 4+offset)]):
                for j, value in enumerate(values):
                    page.insert_text((46+j*170, 178+n*60), value, fontsize=17)
        doc.save(path)


class ExpansionTests(unittest.TestCase):
    setUp = base.ResearchTests.setUp
    cli = base.ResearchTests.cli
    dataset = base.ResearchTests.dataset
    sample = base.ResearchTests.sample

    def scanned(self):
        with patch("tests.test_research.paper", side_effect=paper):
            return self.sample()

    @unittest.skipUnless(page_analysis.PYTHON.is_file(), "optional RapidOCR and img2table environment")
    def test_real_ocr_and_complex_tables(self):
        source = self.scanned()
        indexed = self.cli("index", "--doi", DOI, "--ocr")
        self.assertEqual(1, indexed["ocr"][0]["processed"])
        second = self.cli("ocr", DOI)["pages"][0]
        self.assertEqual((2, True, "rapidocr"), (second["page"], second["reused"], second["origin"]))
        self.assertIn("中文测试", second["text"])
        self.assertIn("FICTIONAL SCAN REPORT", second["text"])
        self.assertEqual(["Alpha", "17.5", "6 days"], second["tables"][0]["rows"][1])
        self.assertTrue(second["lines"][0]["polygon"])
        self.assertGreater(second["lines"][0]["confidence"], 0)
        page = self.cli("read", DOI, "--pages", "2", "--tables", "--image", "--save")["pages"][0]
        self.assertEqual("", page["native_text"])
        self.assertTrue(Path(page["image"]).is_file())
        hit = self.cli("find", "中文测试", "--exact")["matches"][0]
        self.assertEqual(("rapidocr", True, 2), (hit["origin"], hit["needs_verification"], hit["page"]))
        self.cli("note", DOI, "--page", "2", "--quote", "中文测试", code=1)
        self.cli("note", DOI, "--page", "2", "--quote", "中文测试", "--ocr")
        self.assertEqual("rapidocr", self.cli("notes")["notes"][0]["origin"])
        table = self.cli("tables", DOI, "--pages", "3-4", "--header-rows", "2", "--join", "--save")
        self.assertTrue(table["pages"][0]["tables"][0]["merged_cells"])
        group = table["tables"][0]
        self.assertEqual([3, 4], group["pages"])
        self.assertTrue(group["continuation_candidate"])
        self.assertEqual("Measurements / Final", group["header"][2])
        self.assertEqual(6, len(group["rows"]))
        self.assertEqual(("26", 4), (group["rows"][-1]["cells"][-1], group["rows"][-1]["page"]))
        with Path(table["csv_path"]).open(encoding="utf-8-sig", newline="") as f:
            self.assertEqual(18, len(list(csv.DictReader(f))))
        output = self.cli("extract", DOI, "--tables", "--field", "数值=Measurements / Final",
                          "--field", "扫描=中文测试", "--header-rows", "2", "--limit", "10")
        cells = [h for h in output["evidence"] if h["status"] == "table_candidate"]
        self.assertEqual(["21", "22", "23", "24", "25", "26"], [h["value"] for h in cells])
        self.assertTrue(all(h["cell_bbox"] for h in cells))
        self.assertTrue(any(h.get("origin") == "rapidocr" for h in output["evidence"]))
        source.write_bytes(b"changed")
        self.cli("ocr", DOI, code=1)
        self.assertEqual([], self.cli("notes", code=4)["notes"])

    def test_citation_chase_preserves_paths_and_does_not_enqueue(self):
        rid = self.cli("import", str(self.dataset()), "--use-labels")["review_id"]
        def works(url):
            params = parse_qs(urlsplit(url).query)
            condition = params["filter"][0]
            if condition == "doi:" + DOI:
                result = [dict(id="https://openalex.org/W11", title=TITLE, doi=DOI,
                               referenced_works=["https://openalex.org/W77", "W77", "W11", "invalid"])]
            elif condition == "doi:10.1234/miss":
                result = [dict(id="W22", title="Other fictional trial", doi="10.1234/miss", referenced_works=["W77"])]
            elif condition in ("openalex_id:W77", "cites:W11", "cites:W22"):
                result = [dict(id="https://openalex.org/W77", title="Invented reference", doi="10.1234/add",
                               abstract_inverted_index={"sample": [1], "Another": [0]})]
            else:
                self.fail("unexpected citation lookup")
            return dict(results=result, meta=dict(count=len(result)))

        with patch("ablesci.papers.literature_search.get_json", side_effect=works):
            self.cli("chase", rid, "--ids", "9", code=1)
            self.cli("chase", rid, "--limit", "51", code=1)
            first = self.cli("chase", rid, "--ids", "1,2")
            repeat = self.cli("chase", rid)
        self.assertEqual([4], first["changes"]["added"])
        self.assertEqual([], repeat["changes"]["added"])
        self.assertEqual(4, len(repeat["records"]))
        self.assertEqual({"include": 1, "exclude": 1, "undecided": 2}, repeat["labels"])
        history = self.cli("history", rid)
        self.assertEqual(4, len(history["paths"]))
        self.assertEqual({("backward", 1), ("backward", 2), ("forward", 1), ("forward", 2)},
                         {(p["direction"], p["seed"]) for p in history["paths"]})
        exported = self.cli("export", rid)
        details = json.loads(Path(exported["json_path"]).read_text("utf8"))
        self.assertEqual(2, len(details["discovery_history"]))
        self.assertEqual([], self.store.snapshot()["items"])

    def test_seed_mismatch_retraction_and_partial_chase(self):
        rid = self.cli("import", str(self.dataset()), "--use-labels")["review_id"]
        with patch("ablesci.papers.literature_search.works_by_filter") as call:
            call.return_value = dict(id="W1", doi=DOI, title="Completely unrelated publication", referenced_works=["W9"])
            blocked = self.cli("chase", rid, code=4)
            self.assertEqual(1, call.call_count)
            self.assertEqual([], blocked["changes"]["added"])
            seed = dict(id="W1", doi=DOI, title=TITLE, referenced_works=["W9"])
            call.side_effect = [seed, ValueError("unavailable"), ([dict(id="W8", title="Example")], 7)]
            partial = self.cli("chase", rid, code=4)
            self.assertEqual([4], partial["changes"]["added"])
            self.assertTrue(partial["changes"]["runs"][0]["more"])
            call.side_effect = [dict(seed, is_retracted=True)]
            retracted = self.cli("chase", rid, code=4)
            self.assertEqual([1], retracted["changes"]["retracted"])
        self.cli("collect", rid, code=1)
        self.assertFalse(self.store.snapshot()["items"])

    def test_incremental_windows_paging_partial_failure_and_no_repeat(self):
        seen = []
        def fetch(c, req, abstracts):
            seen.append(req)
            if req["source"] == "pubmed":
                if len(seen) == 4:
                    raise ValueError("temporary")
                record = dict(id="PMID:11", pmid="11", title=TITLE, doi=DOI, abstract="Fictional study")
                return dict(records=[record], total=1)
            if len(seen) == 1:
                return dict(records=[dict(id="W1", doi=DOI, title=TITLE)], total=1)
            if req["cursor"] == "*":
                return dict(records=[dict(id="W2", title="Fictional new result", doi="10.1234/new")],
                            total=2, next_cursor="next")
            return dict(records=[dict(id="W3", title="No identifier")], total=2, next_cursor="end")
        with patch("ablesci.server.api_research.literature_page", side_effect=fetch), \
             patch("ablesci.papers.discovery.now", return_value="2026-12-12T20:00:00+08:00"):
            rid = self.cli("search", "Fiction OR example", "--year-from", "2019", "--open-access",
                           "--page-size", "1", "--include", "fictional")["review_id"]
            self.cli("decide", rid, "exclude", "--ids", "1", "--reason", "outside scope")
            initial = self.cli("update", rid, "--since", "2026-11-03", code=4)
            self.assertEqual(["openalex", "pubmed"], initial["changes"]["pending_sources"])
            self.assertEqual([2], initial["changes"]["added"])
            self.assertEqual("2026-11-03", seen[2]["publication_since"])
            self.assertIn("(Fiction OR example) AND (2026/11/03[crdt] : 2026/12/12[crdt])", seen[3]["query"])
            resumed = self.cli("update", rid)
            self.assertEqual("next", seen[4]["cursor"])
            self.assertEqual(seen[3]["query"], seen[5]["query"])
            self.assertEqual([3], resumed["changes"]["added"])
            self.assertEqual([], resumed["changes"]["pending_sources"])
            latest = self.cli("update", rid, "--pages", "2")
            self.assertEqual("2026-12-05", seen[6]["publication_since"])
            self.assertEqual([], latest["changes"]["added"])
            self.assertEqual(3, latest["changes"]["duplicates"])
            replay = self.cli("update", rid, "--full", "--pages", "2")
            self.assertNotIn("publication_since", seen[-3])
            self.assertEqual("Fiction OR example", seen[-1]["query"])
            self.assertTrue(all(s["year_from"] == 2019 and s["open_access"] for s in seen))
            self.assertEqual({"exclude": 1, "undecided": 2}, replay["labels"])
            self.assertEqual("outside scope", next(r["reason"] for r in replay["records"] if r["number"] == 1))
            self.assertEqual(["fictional"], replay["rules"]["include"])
            self.cli("update", rid, "--since", "2030-01-01", code=1)
            self.cli("update", rid, "--pages", "6", code=1)
        self.assertEqual(4, len(self.cli("history", rid)["events"]))
        self.assertEqual([], self.store.snapshot()["items"])

    def test_date_bounds_retraction_and_failure_preserve_existing_review(self):
        work = dict(id="W42", title=TITLE, doi=DOI)
        with patch("ablesci.papers.literature_search.get_json") as get:
            get.return_value = dict(results=[work], meta=dict(count=1))
            rid = self.cli("search", "fiction", "--source", "openalex", "--year-from", "2021", "--year-to", "2024")["review_id"]
            self.cli("decide", rid, "include", "--ids", "1", "--reason", "matched")
            get.return_value = dict(results=[dict(work, is_retracted=True)], meta=dict(count=1))
            res = self.cli("update", rid, "--since", "2019-12-31", code=4)
            params = parse_qs(urlsplit(get.call_args.args[0]).query)
            self.assertEqual(["from_publication_date:2021-01-01,to_publication_date:2024-12-31"], params["filter"])
            self.assertEqual([1], res["changes"]["retracted"])
            get.side_effect = ValueError("simulated service failure")
            self.cli("update", rid, "--full", code=1)
        self.assertEqual(1, len(self.cli("history", rid)["events"]))
        self.cli("collect", rid, code=1)

    def test_concurrent_snapshot_change_rejected(self):
        rid = self.cli("import", str(self.dataset()))["review_id"]
        with workspace(self.store, "default") as db:
            first = screening.load(db, rid)
        self.cli("update", rid, "--file", str(self.dataset()))
        with workspace(self.store, "default") as db, self.assertRaises(ValueError):
            discovery.apply(db, self.store, first, [], dict(action="update", warnings=[]))

    def test_uncertain_continuations_and_missing_engine(self):
        def section(page, titles):
            return dict(page=page, origin="pdf", read="check", tables=[
                dict(rows=[["Group", t], ["A", "8"]], cell_boxes=[[], []], bbox=[]) for t in titles])
        pages = [section(1, ["Units"]), section(2, ["Weeks"]), section(3, ["Weeks", "Weeks"]), section(5, ["Weeks"])]
        groups = page_analysis.summarize(pages, 1, True)
        self.assertTrue(all(not row["continuation_candidate"] for row in groups))
        self.scanned()
        self.cli("index", "--library")
        with patch.object(page_analysis, "PYTHON", self.base / "missing"):
            self.cli("ocr", DOI, code=1)
            self.cli("ocr", DOI, "--pages", "44", code=1)
        self.assertEqual("pdf", self.cli("read", DOI, "--pages", "2")["pages"][0]["origin"])

    def test_local_file_preview_does_not_index_archive_or_enqueue(self):
        file = self.base / "fictional scan.pdf"
        with pymupdf.open() as doc:
            page = doc.new_page(width=560, height=600)
            page.insert_image(page.rect, stream=scan())
            doc.save(file)
        before = file.read_bytes()
        line = dict(text="Fictional", polygon=[[10, 20], [50, 20], [50, 35], [10, 35]], confidence=.9)
        with patch.object(page_analysis, "_worker", return_value=[dict(lines=[line], tables=[])]):
            result = self.cli("ocr", "--file", str(file), "--save")
            self.assertTrue(result["preview_only"])
            self.assertFalse(result["identity_verified"])
            self.assertEqual("Fictional", result["pages"][0]["text"])
            self.assertEqual("", result["pages"][0]["read"])
            self.assertTrue(Path(result["csv_path"]).is_file())
            self.cli("ocr", DOI, "--file", str(file), code=1)
            self.cli("tables", "--file", str(file), "--header-rows", "0", code=1)
        self.assertEqual(before, file.read_bytes())
        with workspace(self.store, "default") as db:
            for name in ("documents", "passages", "ocr_passages", "page_analysis"):
                self.assertEqual(0, db.execute(f"SELECT count(*) FROM {name}").fetchone()[0])
        self.assertEqual([], self.store.snapshot()["items"])
        file.write_bytes(b"invalid")
        self.cli("ocr", "--file", str(file), code=1)

    def test_ocr_cache_checksum_note_staleness_and_account_boundary(self):
        self.scanned()
        self.cli("index", "--library")
        def detect(text):
            return [dict(lines=[dict(text=text, confidence=.95, polygon=[])], tables=[])]
        with patch.object(page_analysis, "_worker", side_effect=[detect("Example first"), detect("Example second")]):
            self.cli("ocr", DOI, "--pages", "2")
            self.cli("note", DOI, "--page", "2", "--quote", "Example", "--ocr")
            self.cli("ocr", DOI, "--pages", "2", "--rebuild")
        self.assertEqual([], self.cli("notes", code=4)["notes"])
        self.assertFalse([r for r in self.cli("find", "first")["matches"] if r["origin"] == "rapidocr"])
        with workspace(self.store, "other") as db:
            self.assertEqual(0, db.execute("SELECT count(*) FROM ocr_passages").fetchone()[0])
        with workspace(self.store, "default") as db:
            db.execute("UPDATE page_analysis SET result='{}' WHERE page=2")
        self.cli("read", DOI, "--pages", "2", code=1)

    def test_csv_update_stable_decisions_and_conflict_replay(self):
        rid = self.cli("import", str(self.dataset()), "--use-labels")["review_id"]
        self.cli("update", rid, code=1)
        file = self.base / "next.csv"
        file.write_text("title,doi,included\n" + TITLE + "," + DOI + ",0\nAnother article," + DOI
                        + ",1\nNo identifier,,1\n", "utf8")
        with patch("ablesci.server.api_research.literature_page", side_effect=AssertionError):
            one = self.cli("update", rid, "--file", str(file), code=4)
            two = self.cli("update", rid, "--file", str(file))
        self.assertEqual([4, 5], one["changes"]["added"])
        self.assertEqual([1, 4], one["changes"]["conflicts"])
        self.assertEqual([], two["changes"]["added"])
        records = {r["number"]: r for r in two["records"]}
        self.assertEqual(["include", "exclude", "undecided", "undecided", "undecided"],
                         [records[i]["label"] for i in range(1, 6)])
        self.assertEqual("从筛选表导入", records[1]["reason"])
        self.cli("collect", rid, code=1)
