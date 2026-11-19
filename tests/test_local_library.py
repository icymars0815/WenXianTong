"""Local library storage and automatic archiving with isolated, fictional PDFs."""
import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pymupdf

from ablesci.flow.core import Store
from ablesci.flow.pipeline import Pipeline
from ablesci.papers import local_library as library


DOI = "10.1234/fictional-library"
TITLE = "Fictional study of citrus peel phenolics"


class LocalLibraryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.index = self.root / "literature" / "list.csv"

    def item(self, name="first", doi=DOI, source="oa", **fields):
        path = Path("oa" if source == "oa" else "downloads") / (name + ".pdf")
        original = self.root / path
        original.parent.mkdir(exist_ok=True)
        with pymupdf.open() as doc:
            doc.new_page().insert_text((40, 40), f"{fields.get('title', TITLE)}\n{doi}\n{name}")
            doc.save(original)
        digest = hashlib.sha256(original.read_bytes()).hexdigest()
        details = dict(source="import", status="checked", done_via="oa") if source == "oa" else dict(
            source="website", status="downloaded", owned=True, assist_url="https://www.ablesci.com/assist/detail?id=abc")
        item = dict(details, id=name, doi=doi, title=TITLE, pdf=str(path),
                    verification=dict(status="identity_match", sha256=digest, primary_dois=[doi]),
                    metadata_ref=dict(year=2024, authors=["Example, Jane", "Fictional J. Author"]))
        item.update(fields)
        return original, item

    def test_archive_is_idempotent_and_records_relative_paths_in_excel_compatible_csv(self):
        original, item = self.item(title="=示例虚构文献 / Phenolics")
        before = original.read_bytes()
        row = library.archive(self.root, item)
        self.assertEqual("2024", row["pdf_path"].split("/")[0])
        self.assertEqual("Example, Jane; Fictional J. Author", row["authors"])
        self.assertEqual("oa", row["source"])
        self.assertEqual(before, library.resolve_pdf(self.root, row).read_bytes())
        self.assertEqual(before, original.read_bytes())
        saved_index = self.index.read_bytes()
        self.assertTrue(saved_index.startswith(b"\xef\xbb\xbf"))
        self.assertIn("'=示例", saved_index.decode("utf-8-sig"))
        self.assertEqual(row, library.archive(self.root, item))
        self.assertEqual(saved_index, self.index.read_bytes())
        self.assertEqual([row], library.rows(self.root))
        self.assertEqual(row, library.lookup(self.root, "https://doi.org/" + DOI.upper()))

    def test_missing_copy_can_be_restored_and_changed_copy_is_preserved(self):
        original, item = self.item()
        row = library.archive(self.root, item)
        path = library.resolve_pdf(self.root, row)
        path.unlink()
        self.assertIsNone(library.lookup(self.root, DOI))
        self.assertEqual("missing", library.find(self.root, query="https://doi.org/" + DOI)[0]["file_status"])
        self.assertEqual(row, library.archive(self.root, item))
        self.assertEqual(original.read_bytes(), path.read_bytes())
        path.write_bytes(b"User-edited archived bytes")
        self.assertEqual("changed", library.find(self.root, title="citrus peel")[0]["file_status"])
        self.assertIsNone(library.lookup(self.root, DOI))
        with self.assertRaises(ValueError):
            library.archive(self.root, item)
        self.assertEqual(b"User-edited archived bytes", path.read_bytes())
        self.assertEqual([row], library.rows(self.root))

    def test_same_doi_different_pdf_cannot_replace_previous_record(self):
        _, item = self.item()
        row = library.archive(self.root, item)
        _, other = self.item("other", source="website")
        with self.assertRaises(ValueError):
            library.archive(self.root, other)
        self.assertEqual([row], library.rows(self.root))
        self.assertEqual(1, len(list(self.index.parent.rglob("*.pdf"))))

    def test_preview_ignores_unverified_and_unauthorized_sources_and_checks_bytes(self):
        original, item = self.item()
        self.assertTrue(library.eligible(self.root, item))
        self.assertFalse(self.index.parent.exists())
        for modified in (
            dict(item, status="oa_review", done_via=None),
            dict(item, source="demo"),
            dict(item, pdf="../outside.pdf"),
            dict(item, pdf=str(original)),
            dict(item, verification=dict(item["verification"], review_blockers=["supplement"])),
            dict(item, verification=dict(item["verification"], status="conflict")),
        ):
            self.assertIsNone(library.archive_row(self.root, modified))
        _, website = self.item("site", source="website")
        self.assertTrue(library.eligible(self.root, website))
        self.assertFalse(library.eligible(self.root, dict(website, owned=False)))
        self.assertFalse(library.eligible(self.root, dict(website, assist_url="https://other.example/assist/detail?id=abc")))
        original.write_bytes(b"%PDF-1.7\nChanged bytes")
        self.assertIsNone(library.archive(self.root, item))
        self.assertFalse(self.index.parent.exists())
        self.assertIsNone(library.resolve_pdf(self.root, dict(pdf_path="../oa/first.pdf")))

    def test_no_doi_match_requires_unique_full_title_and_corroboration(self):
        _, item = self.item()
        row = library.archive(self.root, item)
        author = dict(title=TITLE, authors=["Example, J."])
        refs = [author, dict(author, year=2023), dict(author, year=2024), dict(author, title="citrus"),
                dict(author, authors=[]), dict(author, authors=["Invalid Person"]), dict(author, doi=DOI),
                dict(doi=DOI, title="Different fictional research topic")]
        self.assertEqual([row, None, row, None, None, None, row, None], library.match_many(self.root, refs))
        _, other = self.item("second", doi="10.1234/another-fictional")
        other["metadata_ref"] = dict(other["metadata_ref"], year=2025)
        library.archive(self.root, other)
        self.assertEqual([None, row], library.match_many(self.root, [author, dict(author, year=2024)]))

    def test_ai_verification_must_be_for_the_exact_file_and_target(self):
        _, item = self.item(source="website")
        item["verification"]["status"] = "review"
        passed = dict(status="passed", doi=DOI, sha256=item["verification"]["sha256"])
        self.assertFalse(library.eligible(self.root, item))
        self.assertFalse(library.eligible(self.root, dict(item, ai_verification=dict(passed, doi="10.1234/other"))))
        self.assertFalse(library.eligible(self.root, dict(item, ai_verification=dict(passed, sha256="a" * 64))))
        row = library.archive(self.root, dict(item, ai_verification=passed))
        self.assertEqual("ai_verified", row["verification"])

    def test_concurrent_archive_keeps_one_row_per_doi_without_lost_updates(self):
        items = [self.item(f"item-{i}", doi=f"10.1234/library-{i}")[1] for i in range(8)]
        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(lambda item: library.archive(self.root, item), items * 2))
        self.assertCountEqual([item["doi"] for item in items], [row["doi"] for row in library.rows(self.root)])

    def test_copy_survives_failure_to_write_index_and_retry_recovers(self):
        original, item = self.item()
        with patch.object(library, "_write_index", side_effect=OSError("test failure")):
            with self.assertRaises(OSError):
                library.archive(self.root, item)
        self.assertFalse(self.index.exists())
        row = library.archive(self.root, item)
        self.assertEqual(original.read_bytes(), library.resolve_pdf(self.root, row).read_bytes())
        self.assertEqual([row], library.rows(self.root))

    def test_pipeline_retries_missing_and_changed_source_after_backoff(self):
        for source, issue in (("oa", "missing"), ("website", "changed")):
            with self.subTest(source=source, issue=issue):
                store = Store(self.root)
                original, fields = self.item(source, doi=f"10.1234/retry-{source}", source=source)
                document = original.read_bytes()
                iid = store.add(TITLE, fields["doi"], fields["source"])
                store.update(iid, **{key: value for key, value in fields.items() if key != "id"})
                self.assertTrue(store.get(iid)["library_archive_pending"])
                if issue == "missing":
                    original.unlink()
                else:
                    with pymupdf.open() as other:
                        other.new_page().insert_text((40, 40), "Different fictional paper")
                        original.write_bytes(other.tobytes())
                clock = SimpleNamespace(monotonic=lambda: 100)
                with patch("ablesci.flow.pipeline.time", clock):
                    pipeline = Pipeline(store, SimpleNamespace(active_id="default"), None, start=False)
                    self.assertEqual([iid], pipeline.library_step())
                    pipeline.library_thread.join(timeout=10)
                    self.assertFalse(pipeline.library_thread.is_alive())
                    self.assertTrue(Store(self.root).get(iid)["library_archive_pending"])
                    self.assertIsNone(library.lookup(self.root, fields["doi"]))
                    self.assertEqual([], pipeline.library_step())
                    original.write_bytes(document)
                    self.assertTrue(library.eligible(self.root, store.get(iid)))
                    self.assertEqual([], pipeline.library_step())
                    clock.monotonic = lambda: 100 + pipeline.LIBRARY_RETRY_SECONDS
                    self.assertEqual([iid], pipeline.library_step())
                    pipeline.library_thread.join(timeout=10)
                    self.assertFalse(pipeline.library_thread.is_alive())
                    self.assertFalse(Store(self.root).get(iid)["library_archive_pending"])
                    row = library.lookup(self.root, fields["doi"])
                    self.assertEqual(document, library.resolve_pdf(self.root, row).read_bytes())
                    self.assertEqual([], pipeline.library_step())

    def test_pipeline_archives_new_verified_oa_and_website_items_after_restart(self):
        store = Store(self.root)
        _, historical = self.item("old", doi="10.1234/old")
        historical.pop("id")
        store.add(**historical)
        for source in ("oa", "website"):
            doi = f"10.1234/new-{source}"
            _, fields = self.item("new-" + source, doi=doi, source=source)
            iid = store.add(TITLE + " " + source, doi, fields["source"])
            store.update(iid, **{key: value for key, value in fields.items() if key != "id"})
            self.assertTrue(store.get(iid)["library_archive_pending"])
        store = Store(self.root)
        pipeline = Pipeline(store, SimpleNamespace(active_id="default"), None, start=False)
        ids = pipeline.library_step()
        self.assertEqual(2, len(ids))
        pipeline.library_thread.join(timeout=10)
        self.assertFalse(pipeline.library_thread.is_alive())
        self.assertEqual({"oa", "website"}, {row["source"] for row in library.rows(self.root)})
        self.assertTrue(all(not store.get(iid).get("library_archive_pending") for iid in ids))
        self.assertEqual([], pipeline.library_step())
        self.assertIsNone(library.lookup(self.root, "10.1234/old"))


if __name__ == "__main__":
    unittest.main()
