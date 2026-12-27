"""Offline research workflow. Documents, abstracts, labels and account names are fictional."""
import contextlib
import csv
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf

from ablesci.cli import kytdl
from ablesci.cli.kytdl_client import Client
from ablesci.papers import knowledge, local_library, pdf_review, screening
from ablesci.papers.research_store import workspace
from tests.helpers import start, stop
from tests.test_markdown_software_audit import DOI, TITLE, FRONT, META

ASREVIEW_PYTHON = (Path(__file__).resolve().parents[1] / ".venv-asreview" /
                   ("Scripts/python.exe" if os.name == "nt" else "bin/python"))


def paper(path, doi=DOI, title=TITLE):
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_textbox((40, 40, 550, 760), FRONT.replace(DOI, doi).replace(TITLE, title), fontsize=10)
        doc.new_page().insert_text((40, 60), "Fictional page two, repeated sentence. repeated sentence.")
        doc.new_page().insert_text((40, 60), "Control page contains no study results.")
        page = doc.new_page()
        page.insert_text((40, 60), "The fictional recovery after testing was reported on this page.")
        page.insert_text((40, 100), "虚构示例用于中文全文检索", fontname="china-s")
        for x in (40, 200, 360):
            page.draw_line((x, 180), (x, 300))
        for y in (180, 220, 260, 300):
            page.draw_line((40, y), (360, y))
        for n, row in enumerate([("Group", "Score (units)"), ("Example A", "17.5"), ("Example B", "22.0")]):
            for col, value in enumerate(row):
                page.insert_text((50 + col * 160, 205 + n * 40), value)
        page = doc.new_page()
        page.draw_rect((50, 60, 90, 90), fill=(0, 0, 0))
        doc.save(path)


class ResearchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.srv = start(self.base / "db")
        self.addCleanup(stop, self.srv)
        self.srv.monitor.close()
        self.srv.pipeline.close()
        self.assertFalse(self.srv.pipeline.thread.is_alive())
        self.store = self.srv.store
        self.client = Client(f"http://127.0.0.1:{self.srv.server_port}", self.store.root / ".token")

    def cli(self, *args, code=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            actual = kytdl.main(["research", *args, "--json"], self.client)
        data = json.loads(out.getvalue())
        self.assertEqual(code, actual, data.get("error") or data.get("skipped"))
        return data

    def sample(self, doi=DOI, name=TITLE):
        path = self.store.root / "oa" / (doi.split("/")[-1] + ".pdf")
        path.parent.mkdir(exist_ok=True)
        paper(path, doi, name)
        verification = pdf_review.verify_via_markdown(path, name, doi, self.store.root, dict(META, title=name, doi=doi))
        self.assertEqual("identity_match", verification["status"])
        iid = self.store.add(name, doi, account_id="default", status="checked", verification=verification, done_via="oa",
                             pdf=str(path.relative_to(self.store.root)), authors=META["authors"], year=2024,
                             oa_check={"version": "publishedVersion"})
        self.assertTrue(local_library.archive(self.store.root, self.store.get(iid)))
        return local_library.resolve_pdf(self.store.root, local_library.lookup(self.store.root, doi))

    def dataset(self):
        file = self.base / "虚构清单.csv"
        file.write_text("title,abstract,doi,included\n" + TITLE + ",Dietary recovery after fermentation," + DOI + ",1\n"
                        "Other fictional trial,Animal exposure without intervention,10.1234/miss,0\n"
                        "Missing example,,10.1234/empty,\n", encoding="utf-8-sig")
        return file

    def test_two_online_sources_merge_abstract_by_pmid_and_preserve_query(self):
        works = {"meta": {"count": 2}, "results": [
            {"id": "fiction1", "doi": DOI, "title": TITLE, "abstract_inverted_index": {}},
            {"id": "fiction2", "doi": "10.1234/fake2", "title": "Example two",
             "abstract_inverted_index": {"data": [1], "Synthetic": [0]}}]}
        ids = {"esearchresult": {"count": "2", "idlist": ["111", "222"], "querytranslation": "fiction"}}
        summary = {"result": {"111": {"title": TITLE, "articleids": [{"idtype": "doi", "value": DOI.upper()}]},
                              "222": {"title": "Retracted example", "pubtype": ["Retracted Publication"]}}}
        xml = b"""<PubmedArticleSet>
        <PubmedArticle><MedlineCitation><PMID>222</PMID><Article><Abstract>
        <AbstractText>Unrelated</AbstractText></Abstract></Article></MedlineCitation></PubmedArticle>
        <PubmedArticle><MedlineCitation><PMID>111</PMID><Article><Abstract>
        <AbstractText Label="Aim">Study <i>fictional</i> recovery.</AbstractText></Abstract></Article>
        </MedlineCitation></PubmedArticle></PubmedArticleSet>"""
        with patch("ablesci.papers.literature_search.get_json", return_value=works), \
             patch("ablesci.papers.pubmed.get_json", side_effect=[ids, summary]), \
             patch("ablesci.papers.pubmed.metadata_bytes", return_value=xml), \
             patch("ablesci.papers.pubmed.time.sleep"):
            result = self.cli("search", "fiction", "--include", "recovery")
        self.assertEqual((4, 3), (result["search"]["raw_count"], result["search"]["unique_count"]))
        rows = {r["number"]: r for r in result["records"]}
        self.assertEqual("Aim Study fictional recovery.", rows[1]["abstract"])
        self.assertEqual("pubmed", rows[1]["abstract_source"])
        self.assertEqual(2, len(rows[1]["sources"]))
        self.assertEqual("Synthetic data", rows[2]["abstract"])
        self.assertIn("is_retracted", rows[3]["flags"])
        self.assertEqual([], self.store.snapshot()["items"])

    def test_partial_search_and_absent_abstract_are_not_exclusions(self):
        with patch("ablesci.papers.literature_search.search_works", side_effect=ValueError("暂不可用")), \
             patch("ablesci.papers.literature_search.search_pubmed",
                   return_value=dict(records=[dict(pmid="33", title=TITLE, doi=DOI)])), \
             patch("ablesci.papers.literature_search.pubmed_abstracts", side_effect=ValueError("bad XML")):
            data = self.cli("search", "example", "--exclude", "recovery", code=4)
        self.assertEqual(2, len(data["search"]["warnings"]))
        self.assertEqual("review", data["records"][0]["suggestion"])
        self.assertEqual({"undecided": 1}, data["labels"])

    def test_rank_reopen_and_labels_are_independent_of_suggestions(self):
        data = self.cli("import", str(self.dataset()), "--include", "fermented OR fermentation", "--exclude", "animal",
                        "--rank", "dietary fermentation")
        self.assertEqual({"undecided": 3}, data["labels"])
        self.assertEqual(["priority", "review", "exclude_candidate"], [r["suggestion"] for r in data["records"]])
        self.assertEqual([1, 3, 2], [r["number"] for r in data["records"]])
        rid = data["review_id"]
        self.cli("decide", rid, "include", "--ids", "1,4", "--reason", "invalid", code=1)
        self.cli("collect", rid, code=1)
        self.cli("decide", rid, "include", "--ids", "1", "--reason", "topic")
        self.cli("decide", rid, "exclude", "--ids", "2", "--reason", "different topic")
        snapshot = self.cli("screen", rid)
        self.assertEqual({"include": 1, "exclude": 1, "undecided": 1}, snapshot["labels"])
        self.assertEqual(data["rules"], snapshot["rules"])
        exported = self.cli("export", rid)
        details = json.loads(Path(exported["json_path"]).read_text("utf-8"))
        self.assertEqual(2, len(details["decision_history"]))
        with Path(exported["csv_path"]).open(encoding="utf-8-sig", newline="") as f:
            labels = {r["doi"]: r["included"] for r in csv.DictReader(f)}
        self.assertEqual(["1", "0", ""], [labels[k] for k in (DOI, "10.1234/miss", "10.1234/empty")])
        again = self.cli("import", exported["csv_path"], "--use-labels")
        self.assertEqual(snapshot["labels"], again["labels"])
        self.assertEqual([], self.store.snapshot()["items"])

    def test_optional_ranking_preserves_decisions_and_handles_missing_model(self):
        rid = self.cli("import", str(self.dataset()))["review_id"]
        self.cli("screen", rid, "--asreview", code=1)
        self.cli("decide", rid, "include", "--ids", "1", "--reason", "topic")
        self.cli("decide", rid, "exclude", "--ids", "2", "--reason", "other")
        with patch("ablesci.papers.asreview_rank.subprocess.run") as run:
            run.return_value.returncode = 3
            self.cli("screen", rid, "--asreview", code=1)
            run.return_value.returncode = 0
            run.return_value.stdout = "[1,1]"
            self.cli("screen", rid, "--asreview", code=1)
            run.return_value.stdout = "[0]"
            data = self.cli("screen", rid, "--asreview")
            self.assertEqual((3, 1), (data["records"][0]["number"], data["records"][0]["asreview_rank"]))
            self.assertEqual(1, data["ranking"]["ranked"])
            self.assertNotIn(DOI, run.call_args.kwargs["input"])
            self.assertFalse(Path(run.call_args.kwargs["cwd"]).exists())
        self.assertEqual({"include": 1, "exclude": 1, "undecided": 1}, self.cli("screen", rid)["labels"])
        self.assertEqual([], self.store.snapshot()["items"])

    @unittest.skipUnless(ASREVIEW_PYTHON.is_file(), "optional ASReview environment")
    def test_real_asreview_order_and_reader(self):
        file = self.base / "optional.csv"
        file.write_text("title,abstract,doi,included\n"
                        "Invented dietary recovery,Dietary recovery after fermentation,10.1234/fake.1,1\n"
                        "Fictional geometry,Geometry of a fictional city,10.1234/fake.2,0\n"
                        "Another geometry,Brick walls frame a city,10.1234/fake.3,\n"
                        "Dietary recovery,Fictional recovery after fermentation,10.1234/fake.4,\n", "utf8")
        rid = self.cli("import", str(file), "--use-labels")["review_id"]
        export = self.cli("export", rid, "--asreview")
        data = json.loads(Path(export["json_path"]).read_text("utf8"))
        self.assertEqual([4, 3, 1, 2], [r["number"] for r in data["records"]])
        self.assertEqual(["undecided", "undecided", "include", "exclude"], [r["label"] for r in data["records"]])
        check = """from asreview.data.tabular import CSVReader
from pathlib import Path
import sys
records = CSVReader.read_records(Path(sys.argv[1]), dataset_id=1)
assert len(records) == 4
assert {r.doi:r.included for r in records} == {
    '10.1234/fake.1': 1, '10.1234/fake.2': 0, '10.1234/fake.3': None, '10.1234/fake.4': None}
"""
        subprocess.run([str(ASREVIEW_PYTHON), "-c", check, export["csv_path"]], cwd=self.base,
                       env=dict(os.environ, ASREVIEW_PATH=str(self.base)), capture_output=True, timeout=120, check=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def test_invalid_rules_rollback_and_conflicting_labels_remain_undecided(self):
        self.cli("import", str(self.dataset()), "--rank", "!!!", code=1)
        self.assertEqual([], self.cli("list")["reviews"])
        file = self.base / "conflict.csv"
        file.write_text("title,doi,asreview_label\n" + (TITLE + "," + DOI + ",1\n") + TITLE + "," + DOI + ",0\n", "utf8")
        data = self.cli("import", str(file), "--use-labels")
        self.assertEqual({"undecided": 1}, data["labels"])
        self.assertIn("label_conflict", data["records"][0]["flags"])
        self.cli("collect", data["review_id"], code=1)

    def test_collect_only_the_included_rows_with_zero_budget(self):
        rid = self.cli("import", str(self.dataset()), "--use-labels")["review_id"]
        self.cli("collect", rid, "--ids", "2", code=1)
        task = self.cli("collect", rid)
        self.assertEqual(("free", 0, 1), (task["mode"], task["budget"]["limit"], task["total"]))
        self.assertEqual([task["task_id"]], self.cli("list")["reviews"][0]["task_ids"])
        result = self.cli("index", "--task", task["task_id"], code=4)
        self.assertEqual(0, result["indexed"])
        self.assertEqual([DOI], [x["doi"] for x in result["not_indexed"]])
        self.cli("find", "aim", "--task", task["task_id"], code=1)
        iid = task["papers"][0]["id"]
        self.assertFalse(self.store.get(iid)["request_confirmed"])
        self.assertEqual("free", self.store.get(iid)["task_mode"])
        self.assertEqual(DOI, self.store.get(iid)["doi"])
        self.assertEqual(1, len(self.store.snapshot()["items"]))

    def test_conflicting_titles_cannot_be_merged_or_collected(self):
        file = self.base / "test.csv"
        file.write_text("doi,title,included\n" + DOI + ",First fictional story,1\n" + DOI + ",Different subject and design,1\n", "utf-8")
        data = self.cli("import", str(file), "--use-labels")
        self.assertEqual(2, len(data["records"]))
        self.assertTrue(all("doi_conflict" in r["flags"] for r in data["records"]))
        self.cli("collect", data["review_id"], code=1)
        self.assertEqual([], self.store.snapshot()["items"])

    def test_read_late_pages_original_image_and_table_values(self):
        self.sample()
        reply = self.cli("index", "--doi", DOI)
        self.assertEqual(1, reply["indexed"])
        self.assertTrue(any("5" in s for s in reply["papers"][0]["warnings"]))
        self.assertEqual(1, self.cli("index", "--library")["reused"])
        data = self.cli("read", DOI, "--pages", "4-5", "--tables", "--image", "--save")
        self.assertEqual(5, data["document"]["pages"])
        self.assertIn("## Page 5", Path(data["markdown_path"]).read_text("utf-8"))
        self.assertTrue(Path(data["tables_path"]).is_file())
        plain = io.StringIO()
        with contextlib.redirect_stdout(plain):
            self.assertEqual(0, kytdl.main(["research", "read", DOI, "--pages", "4"], self.client))
        self.assertGreater(len(data["pages"][0]["text"]), 60)
        self.assertIn(data["pages"][0]["text"], plain.getvalue())
        self.assertEqual(["Example A", "17.5"], data["pages"][0]["tables"][0]["rows"][1])
        self.assertTrue(Path(data["pages"][1]["image"]).read_bytes().startswith(b"\x89PNG"))
        self.cli("read", DOI, "--pages", "6", code=1)
        evidence = self.cli("extract", DOI, "--field", "评分=Score", "--tables", "--save")["evidence"]
        cells = [h for h in evidence if h["status"] == "table_candidate"]
        self.assertEqual(["17.5", "22.0"], [c["value"] for c in cells])
        self.assertEqual((4, "Example B", "Score (units)"), (cells[1]["page"], cells[1]["cells"][0], cells[1]["matched"]))
        hits = self.cli("extract", DOI, "--field", "评分=Score", "--tables", "--limit", "1")["evidence"]
        self.assertEqual(1, sum(h["status"] == "table_candidate" for h in hits))

    def test_task_fulltext_multilingual_search_and_page_spans(self):
        self.sample()
        rid = self.cli("import", str(self.dataset()), "--use-labels")["review_id"]
        tid = self.cli("collect", rid, "--mode", "local")["task_id"]
        report = self.cli("index", "--task", tid)
        self.assertEqual(1, report["indexed"])
        self.assertEqual(1, self.cli("docs", "--task", tid)["count"])
        coverage = self.cli("find", "nowhere", "--task", tid)["coverage"]
        self.assertEqual((1, 5), (coverage["indexed"], coverage["indexed_pages"]))
        self.assertIn("第 5 页", str(coverage["text_warnings"]))
        for query in ("中文全文", "recovery after testing"):
            hits = self.cli("find", query, "--task", tid, "--exact")["matches"]
            self.assertEqual([4], [h["page"] for h in hits])
            self.assertIn(query, hits[0]["quote"])
        evidence = self.cli("extract", "--task", tid, "--field", "结果=missing OR after testing",
                            "--field", "未命中=nowhere", "--save")
        self.assertTrue(Path(evidence["csv_path"]).is_file())
        first, second = evidence["evidence"]
        self.assertEqual(("candidate", "no_match"), (first["status"], second["status"]))
        text = self.cli("read", first["sha256"][:12], "--pages", "4")["pages"][0]["text"]
        self.assertEqual(first["quote"], text[first["start"]:first["end"]])
        self.assertEqual("after testing", text[first["match_start"]:first["match_end"]])
        self.cli("find", "example", "--task", "foreign", code=1)

    def test_note_exact_source_and_stale_hash_protection(self):
        archived = self.sample()
        self.cli("index", "--library")
        self.cli("note", DOI, "--page", "2", "--quote", "repeated sentence.", code=1)
        self.cli("note", DOI, "--page", "4", "--quote", "fabricated quote", code=1)
        nid = self.cli("note", DOI, "--page", "4", "--quote", "fictional recovery", "--tag", "结果",
                       "--note", "这是解读")["note_id"]
        notes = self.cli("notes", "--tag", "结果", "--save")
        self.assertEqual(nid, notes["notes"][0]["note_id"])
        self.assertEqual([], self.cli("notes", "--query", "unrelated")["notes"])
        archived.write_bytes(b"modified")
        self.assertFalse(self.cli("docs")["documents"][0]["available"])
        self.assertFalse(self.cli("find", "recovery", code=4)["matches"])
        self.assertFalse(self.cli("notes", code=4)["notes"])
        self.assertFalse(self.cli("extract", DOI, "--field", "k=recovery", code=4)["evidence"])
        self.cli("read", DOI, code=1)
        self.assertTrue(self.cli("index", "--library", code=4)["skipped"])

    def test_index_is_account_local_and_tampered_text_requires_rebuild(self):
        self.sample()
        self.cli("index", "--library")
        with workspace(self.store, "other") as db:
            self.assertEqual([], knowledge.catalog(db, self.store, None)["documents"])
        with workspace(self.store, "default") as db:
            db.execute("UPDATE passages SET original='fabricated' WHERE page=4")
        self.cli("read", DOI, "--pages", "4", code=1)
        self.assertEqual(0, self.cli("index", "--library", "--rebuild")["reused"])
        self.assertIn("recovery", self.cli("read", DOI, "--pages", "4")["pages"][0]["text"])

    def test_reject_malformed_input_and_escape_spreadsheet_cells(self):
        self.assertRaises(ValueError, screening.from_csv, "bad\nexample\n", False)
        self.assertRaises(ValueError, screening.from_csv, "title,included\nTitle,2", True)
        file = self.base / "formula.csv"
        file.write_text("title,doi\n=1+1,10.1234/formula\n", encoding="utf8")
        rid = self.cli("import", str(file))["review_id"]
        exported = self.cli("export", rid)
        self.assertIn("'=1+1", Path(exported["csv_path"]).read_text("utf-8-sig"))
        self.cli("extract", DOI, "--field", "a=one", "--field", "a=two", code=1)
        self.cli("read", DOI, "--pages", "1-99999", code=1)
        self.cli("search", "example", "--pages", "99", code=1)
        self.assertEqual([], self.store.snapshot()["items"])
