"""One-command handoff for a local AI, with no external requests or real user files."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf

from ablesci.cli import addons, kytdl
from ablesci.flow import intake
from ablesci.papers import oa_fetch
from tests import test_tasks as base
from tests.helpers import add_batch
from tests.test_ai_takeover import takeover


class SimpleDownloads(unittest.TestCase):
    setUp = base.TaskTests.setUp
    cli = base.TaskTests.cli
    ready = base.TaskTests.ready
    archived = base.TaskTests.archived

    def review_copy(self):
        task = self.cli("get", base.DOI, "--brief", "--mode", "free", "--no-wait")
        iid = task["papers"][0]["id"]
        path = self.store.root / "oa" / (iid + ".pdf")
        path.parent.mkdir(exist_ok=True)
        base.pdf(path, pages=4)
        with pymupdf.open(path) as doc:
            doc.set_metadata({"title": base.TITLE})
            doc.saveIncr()
        v = base.pdf_review.verify_via_markdown(path, "", base.DOI, self.store.root, {"status": "unavailable"})
        self.assertEqual("review", v["status"])
        self.store.update(iid, status="oa_review", pdf="oa/" + path.name, verification=v,
                          oa_check={"status": "downloaded", "version": "publishedVersion"})
        self.store.update_preferences(mcp_website_actions=False, smart_mode=False)
        return task["task_id"], iid, path, v

    def test_oa_evidence_repairs_kept_file_and_delivers_without_website_permissions(self):
        tid, iid, path, v = self.review_copy()
        result = self.cli("resolve", iid, "keep", "--confirmed", code=4)
        self.assertTrue(result["needs_evidence"])
        self.assertFalse(base.local_library.tracking_key(self.store.get(iid)))
        step, = self.cli("task", "status", tid, "--brief", code=4)["next_actions"]
        self.assertEqual("oa", step["evidence"])
        sha = self.cli("text", iid)["sha256"]
        r = self.cli("verify", iid, "--doi", base.DOI, "--title", base.TITLE, "--sha256", sha, "--confirmed")
        self.assertTrue(r["passed"])
        self.assertEqual("oa", r["via"])
        item = self.store.get(iid)
        self.assertEqual(v, item["verification"])
        self.assertTrue(item["library_archive_pending"])
        self.assertEqual("ai_verified", base.local_library.archive(self.store.root, item)["verification"])
        result = self.cli("task", "export", tid, "--brief")
        self.assertEqual("done", result["papers"][0]["status"])
        self.assertEqual(sha, result["papers"][0]["sha256"])
        self.assertFalse(result["next_actions"])
        self.assertFalse(item["request_confirmed"])
        self.assertNotIn("adopt_action", item)
        self.assertEqual(0, result["budget"]["spent"])

    def test_direct_oa_verification_binds_page_doi_title_and_exact_file(self):
        tid, iid, path, v = self.review_copy()
        args = ["verify", iid, "--doi", base.DOI, "--title", base.TITLE, "--sha256", v["sha256"], "--confirmed"]
        for invalid in [args[:-1], args + ["--pages", "2"], args + ["--sha256", "1" * 64],
                        args + ["--doi", "10.1234/wrong"], args + ["--title", "Wrong title"]]:
            self.cli(*invalid, code=1)
            self.assertFalse(self.store.get(iid).get("ai_verification"))
        for blocked in [dict(v, review_blockers=["supplement"]), dict(v, bibliography={"status": "mismatch"}),
                        dict(v, primary_dois=[base.DOI, "10.1234/other"])]:
            self.store.update(iid, verification=blocked)
            self.cli(*args, code=1)
        self.store.update(iid, verification=v)
        self.assertEqual("oa_review", self.store.get(iid)["status"])
        result = self.cli(*args, "--evidence", "markdown")
        self.assertTrue(result["passed"])
        self.assertEqual(1, self.cli("task", "status", tid, "--brief")["done"])
        path.write_bytes(path.read_bytes() + b"changed")
        self.cli(*args, code=1)
        self.assertEqual(0, self.cli("task", "status", tid, "--brief", code=4)["done"])

    def test_one_command_local_hit_does_not_enqueue(self):
        source, _ = self.archived()
        result = self.cli("get", base.DOI, "--brief")
        self.assertFalse(result["next_actions"])
        self.assertEqual("auto", result["mode"])
        self.assertIsNone(result["batch_id"])
        self.assertEqual(1, len(self.store.snapshot()["items"]))
        self.assertNotIn("entries", result["budget"])
        paper, = result["papers"]
        self.assertEqual("local_library", paper["via"])
        self.assertEqual(source.read_bytes(), Path(paper["path"]).read_bytes())
        self.assertEqual(64, len(paper["sha256"]))
        self.assertNotIn("original", paper)

    def test_wait_can_be_followed_by_a_single_json_and_bound_preview(self):
        result = self.cli("get", "10.1234/fake\n10.1234/fake\n10.1234/other", "--brief", "--budget", "50",
                          "--no-paid-download", "--no-wait")
        tid = result["task_id"]
        self.assertEqual("watch", result["next_actions"][0]["action"])
        self.assertTrue(result["no_paid_download"])
        a, b = self.store.snapshot()["tasks"][tid]["item_ids"]
        self.store.update(a, oa_check=dict(status="not_oa"))
        waiting = self.cli("task", "status", tid, "--brief")
        self.assertEqual(["watch"], [s["action"] for s in waiting["next_actions"]])
        with patch("ablesci.cli.kytdl.time.sleep") as sleep:
            def finish(_):
                self.store.update(b, oa_check=dict(status="failed"), note="--confirmed")
                intake.next_screening(self.store)
            sleep.side_effect = finish
            result = self.cli(*waiting["next_actions"][0]["args"][:-1], code=4)
        failed, preview = result["next_actions"]
        self.assertEqual(dict(action="oa_failed", number=3), failed)
        self.assertEqual(["confirm", tid, "--ids", a, "--json"], preview["args"])
        details = self.cli(*preview["args"][:-1])
        self.assertEqual(10, details["estimated_points"])
        self.assertTrue(details["preview_id"])
        self.assertFalse(self.store.get(a)["request_confirmed"])
        self.assertFalse(self.store.get(b)["request_confirmed"])

    def test_only_new_rows_in_mixed_task_can_be_previewed(self):
        other, a, _ = self.ready()
        result = self.cli("get", "10.1234/alpha\n10.1234/new", "--brief", "--no-wait", code=4)
        tid = result["task_id"]
        new, = self.store.snapshot()["tasks"][tid]["item_ids"]
        self.store.update(new, oa_check=dict(status="not_oa"))
        intake.next_screening(self.store)
        result = self.cli("task", "status", tid, "--brief", code=4)
        old, current = result["next_actions"]
        self.assertEqual("check_original", old["action"])
        self.assertEqual(["result", a, "--json"], old["args"])
        self.assertNotIn(other, current["args"])
        self.assertEqual(["confirm", tid, "--ids", new, "--json"], current["args"])

    def test_excess_total_does_not_send_all_rows_to_preview(self):
        tid, a, b = self.ready(budget=10)
        result = self.cli("task", "status", tid, "--brief", code=4)
        step, = result["next_actions"]
        self.assertEqual(dict(action="needs_user", reason="task_budget", ids=[a, b], estimated_points=20), step)

    def test_background_retry_is_visible_after_reopening_a_task(self):
        tid, a, b = self.ready()
        future = "2099-05-01T00:00:00+00:00"
        self.store.update(a, oa_check=dict(status="failed", retry_at=future, retry_count=2))
        self.store.update(b, request_confirmed=True, request_reward=10,
                          publish_retry=dict(kind="reference", count=1, next_at=future))
        result = self.cli("task", "status", tid, "--brief")
        self.assertEqual(["watch"], [s["action"] for s in result["next_actions"]])
        first, second = result["papers"]
        self.assertEqual(dict(kind="oa", count=2, next_at=future), first["retry"])
        self.assertEqual(dict(kind="reference", count=1, next_at=future), second["retry"])
        self.assertEqual(second["retry"], self.cli("result", b)["retry"])

    def test_even_with_takeover_free_and_local_misses_never_escalate(self):
        self.store.update_preferences(**takeover(auto=10))
        local = self.cli("get", base.DOI, "--brief", "--mode", "local")
        self.assertEqual("no_match", local["next_actions"][0]["action"])
        tid, a, b = self.ready(mode="free")
        self.store.update(b, oa_check=dict(status="needs_human"))
        result = self.cli("task", "status", tid, "--brief", code=4)
        self.assertEqual(["no_match", "needs_user"], [s["action"] for s in result["next_actions"]])
        self.assertEqual([], self.pipeline.ai_auto_confirm())
        self.assertFalse(self.store.get(a)["request_confirmed"])

    def test_classic_batch_transient_error_does_not_authorize_a_request(self):
        self.store.update_preferences(**takeover(auto=10))
        iid, = add_batch(self.server, 1)
        self.store.update(iid, oa_check=None)
        intake.mark(self.store, "B1", "default", screening_done_at=None)
        with patch.object(self.pipeline, "fill_from_metadata", return_value=None), patch.object(self.pipeline, "zotero_check"), \
                patch.object(oa_fetch, "fetch_open_access", return_value=dict(status="failed", attempts=[dict(status=503)])):
            self.pipeline.oa_run(iid)
            item = self.store.get(iid)
            self.assertTrue(item["oa_check"]["retry_at"])
            self.assertEqual(("screening", False), kytdl.get_row(item, {}, {}, 0))
            self.assertFalse(intake.classify(item)["selectable"])
            self.pipeline.oa_run(iid)
            self.assertEqual(2, self.store.get(iid)["oa_check"]["retry_count"])
            self.pipeline.oa_run(iid)
        self.assertIsNone(intake.next_screening(self.store))
        self.assertEqual([], self.pipeline.ai_auto_confirm())
        item = self.store.get(iid)
        self.assertFalse(item["request_confirmed"])
        self.assertEqual(("oa_failed", True), kytdl.get_row(item, dict(phase="awaiting_confirmation"), {}, 0, auto=10))
        reply = self.cli("get", item["doi"], code=4)
        self.assertEqual(("attention", "failed", iid),
                         tuple(reply["papers"][0][k] for k in ("status", "oa_status", "id")))
        self.assertFalse(any(a["action"] == "preview_points" for a in reply["next_actions"]))
        self.assertFalse(self.store.get(iid)["request_confirmed"])


class OptionalSetup(unittest.TestCase):
    cli = base.TaskTests.cli
    client = object()

    def test_separate_skill_install_keeps_local_edits(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp):
            self.assertEqual("missing", self.cli("addons", "list", "codex")["addons"]["codex"]["status"])
            self.assertFalse((Path(tmp) / "skills").exists())
            install = ("addons", "install", "codex")
            result = self.cli(*install)
            self.assertEqual(result, self.cli(*install))
            folder = Path(result["addons"]["codex"]["path"])
            self.assertTrue((folder / "agents/openai.yaml").is_file())
            file = folder / "SKILL.md"
            self.assertIn(str(addons.ROOT).replace("'", "''"), file.read_text(encoding="utf8"))
            file.write_text("local edit", encoding="utf8")
            self.cli(*install, code=1)
            self.assertEqual("local edit", file.read_text(encoding="utf8"))

    def test_list_does_not_install_and_worker_only_uses_its_own_env(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(addons, "ROOT", Path(tmp).resolve()), \
                patch.object(addons, "_run", return_value=True) as run:
            tmp = Path(tmp).resolve()
            req = Path(tmp) / "requirements-ocr.txt"
            req.write_text("fictional==1.0", encoding="utf8")
            self.assertEqual("missing", self.cli("addons", "list", "ocr")["addons"]["ocr"]["status"])
            self.cli("addons", "install", code=1)
            run.assert_not_called()
            env = Path(tmp) / ".venv-ocr"
            env.mkdir()
            self.cli("addons", "install", "ocr", code=1)
            run.assert_not_called()
            (env / "pyvenv.cfg").touch()
            python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            python.parent.mkdir()
            python.touch()
            run.side_effect = [False, True, True, True]
            self.cli("addons", "install", "ocr")
            for call in run.call_args_list:
                self.assertEqual(str(python), call.args[0][0])
            self.assertEqual(["install", "-r", str(req)], run.call_args_list[1].args[0][-3:])
