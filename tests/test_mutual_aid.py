"""End-to-end CLI requests against an ephemeral service. All site and metadata responses are fictional."""
import contextlib
import csv
import hashlib
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

from ablesci.cli.kytdl_client import ServiceDown
from ablesci.flow import intake, tasks
from ablesci.flow.core import Store, now
from ablesci.flow.pipeline import account_publish_gate
from ablesci.papers import local_library, metadata, oa_fetch, pdf_review
from ablesci.website import reference_check
from ablesci.website.agent_account import assist_id
from ablesci.website.agent_common import PreconditionError
from ablesci.website.download_policy import RULES_VERSION
from tests import helpers as hp, test_tasks
from tests.test_markdown_software_audit import DOI, TITLE, META, FRONT, pdf
from tests.test_request_safety import LocalCase


class MutualAid(LocalCase):
    def create(self, ref, *opts, code=0):
        return self.cli("get", str(ref), "--no-wait", "--brief", *opts, code=code)

    def item_id(self, tid):
        iid, = self.store.snapshot()["tasks"][tid]["item_ids"]
        return iid

    def screen(self, tid):
        iid = self.item_id(tid)
        self.store.update(iid, oa_check=dict(status="not_oa"))
        intake.mark(self.store, tid, "default", screening_done_at=now())
        return iid

    def approve(self, tid, iid):
        args = ("confirm", tid, "--ids", iid)
        preview = self.cli(*args)
        self.assertEqual(("preview", 0, 10), (preview["code"], preview["confirmed"], preview["estimated_points"]))
        self.assertFalse(self.store.get(iid)["request_confirmed"])
        result = self.cli(*args, "--preview-id", preview["preview_id"], "--confirmed")
        self.assertEqual(1, result["confirmed"])

    def action(self, expected, iid):
        step = self.pipeline.tick_mcp_authorized()
        self.assertEqual((expected, iid), (step["action"], step["item_id"]))
        agent = self.server.agent
        agent._mcp_scope = agent.enqueue.call_args.args[2]["mcp_scope"]
        return agent

    def scripted_form(self, agent):
        form = hp.PublishBase()
        form.page = hp.FakePage("您当前有 500 积分")
        form.script(text=hp.lookup_text(TITLE, DOI), form_doi=DOI, form_title=TITLE, response=dict(code=0))
        agent.page = form.page
        self.addCleanup(setattr, agent, "page", None)
        agent.goto = MagicMock()
        agent.throttled = contextlib.nullcontext
        return form.page

    @staticmethod
    def record(source="Crossref"):
        return dict(doi=DOI, source=source, title=TITLE, kind="journal-article", authors=META["authors"], year=2024)

    def test_confirm_to_delivery_and_reuse(self):
        self.enable(0, 30)
        pipeline = self.pipeline
        pipeline.auto_screen = True
        with patch.object(oa_fetch, "fetch_open_access", return_value=dict(status="not_oa", attempts=[])), \
                patch("ablesci.flow.pipeline.fetch_metadata", return_value=META):
            tid = self.create(DOI, "--budget", "10", "--max-reward", "10", "--no-paid-download")["task_id"]
            iid = self.item_id(tid)
            if pipeline.oa_thread:
                pipeline.oa_thread.join(5)
            pipeline.screen_step()
        self.assertEqual({"needs_points": 1}, self.cli("task", "status", tid, code=4)["counts"])
        self.assertFalse(pipeline.ai_auto_confirm())
        self.approve(tid, iid)
        agent = self.action("publish", iid)
        page = self.scripted_form(agent)
        with patch.object(reference_check, "crossref", return_value=self.record()), \
                patch.object(reference_check, "pubmed", return_value=None):
            agent.publish(iid)
        posted = self.store.get(iid)
        self.assertTrue(posted["reference_check"]["verified"])
        self.assertEqual((1, "confirmed"), (page.submit.clicks, posted["publish_action"]["status"]))
        link = posted["assist_url"]
        agent.page = MagicMock()
        agent.read_points = MagicMock(return_value=490)
        agent.read_assist_listing = MagicMock(return_value=({assist_id(link): (TITLE, link, "待确认")}, ""))
        agent.sync(None)
        self.assertTrue(account_publish_gate(self.store.snapshot(), "default")["blocked"])
        self.action("download", iid)
        incoming = self.tmp / "虚构原件.pdf"
        pdf(incoming, text=FRONT, pages=4)
        digest = hashlib.sha256(incoming.read_bytes()).hexdigest()
        self.store.update(iid, download_file_url=hp.FILE)
        agent.worker._mcp_scope = agent._mcp_scope
        with patch.object(metadata, "fetch_metadata", return_value=META):
            agent.worker.save_download(iid, hp.FakeDownload(incoming.name, incoming.read_bytes()), TITLE, DOI)
        verification = self.store.get(iid)["verification"]
        self.assertEqual(("identity_match", "match", digest),
                         (verification["status"], verification["bibliography"]["status"], verification["sha256"]))
        self.action("adopt", iid)
        card = MagicMock()
        card.locator.return_value.count.return_value = 1
        agent.card_for = MagicMock(return_value=card)
        agent.clear_blocking_layers = MagicMock(return_value=[])
        agent.visible_layers = MagicMock(return_value=[])
        agent.adopt(iid)
        self.assertEqual(1, card.locator.return_value.click.call_count)
        self.assertEqual("confirmed", self.store.get(iid)["adopt_action"]["status"])
        self.assertFalse(account_publish_gate(self.store.snapshot(), "default")["blocked"])
        pipeline.library_step()
        if pipeline.library_thread:
            pipeline.library_thread.join(5)
        tasks.background(self.store, "default", self.server.notifier)
        report = self.cli("task", "status", tid)
        self.assertEqual((1, 10, 0), (report["done"], report["budget"]["spent"], report["budget"]["pending"]))
        folder = Path(report["output"])
        self.assertEqual(1, json.loads((folder / "manifest.json").read_text("utf8"))["done"])
        delivered, = (folder / "文献PDF").glob("*.pdf")
        self.assertEqual(digest, hashlib.sha256(delivered.read_bytes()).hexdigest())
        self.assertEqual(digest, local_library.lookup(self.store.root, DOI)["sha256"])
        self.assertEqual("local_library", self.create(DOI, "--mode", "local")["papers"][0]["via"])
        self.assertEqual(1, len(self.store.snapshot()["items"]))

    def test_login_does_not_load_legacy_credentials(self):
        vault = MagicMock()
        with patch.object(self.server.accounts, "vault", return_value=vault):
            self.cli("login")
        vault.load.assert_not_called()
        self.assertIsNone(self.server.agent.enqueue.call_args.args[2])

    def test_wrong_pdf_is_never_delivered_even_after_site_closure(self):
        self.enable(0)
        requested = "10.1234/fiction-requested"
        other = "Another entirely invented title about an unrelated fictional topic"
        tid = self.create(requested)["task_id"]
        iid = self.item_id(tid)
        path = self.store.root / "wrong.pdf"
        pdf(path, text=FRONT, pages=4)
        v = pdf_review.verify_via_markdown(path, other, requested, self.store.root, META)
        self.assertNotEqual("identity_match", v["status"])
        self.store.update(iid, source="website", title=other, status="adopted", website_status="已完结",
                          owned=True, assist_url=hp.URL, download_file_url=hp.FILE, pdf=path.name,
                          verification=v, request_confirmed=True, adopt_action=dict(status="confirmed", auto=True))
        result = self.cli("result", iid, code=4)
        self.assertEqual(("done", "needs_check", ""), (result["stage"], result["delivery_status"], result["local_path"]))
        self.assertFalse(result["deliverable"])
        self.assertFalse(self.cli("wait", iid, "--until", "done", "--timeout", "1", code=1)["reached"])
        self.server.monitor.scan(self.server.monitor.items())
        notices = [m["kind"] for m in self.server.notifier.inbox() if m["item_id"] == iid]
        self.assertEqual(["needs_action"], notices)
        paper = self.cli("get", requested, "--no-wait", code=4)["papers"][0]
        self.assertEqual("needs_check", paper["status"])
        self.assertFalse(paper.get("path"))
        tasks.background(self.store, "default", self.server.notifier)
        report = self.cli("task", "status", tid, "--brief", code=4)
        self.assertEqual({"needs_check": 1}, report["counts"])
        folder = Path(report["output"])
        self.assertEqual(0, json.loads((folder / "manifest.json").read_text("utf8"))["done"])
        self.assertFalse(list(folder.rglob("*.pdf")))
        self.store.update(iid, website_status="待确认", status="downloaded", request_confirmed=False,
                          request_mcp_auto_publish=False, adopt_action=None)
        result = self.cli("result", iid, code=4)
        self.assertTrue(result["needs_decision"])
        self.assertTrue(result["review_path"])
        self.assertFalse(result["automatic_pending"] or result["local_path"])
        self.assertIsNone(self.pipeline.tick_mcp_authorized())
        self.assertIn(iid, [r.get("id") for r in self.cli("status")["needs_user"]])

    def test_final_checks_cover_damage_missing_evidence_supplement_and_new_retraction(self):
        self.enable(0)
        path = self.store.root / "fixture.pdf"
        pdf(path, text=FRONT, pages=4)
        v = pdf_review.verify_via_markdown(path, TITLE, DOI, self.store.root, META)
        iid = self.store.add(TITLE, DOI, source="website", status="adopted", website_status="已完结", owned=True,
                             assist_url=hp.URL, pdf=path.name, verification=v, adopt_action=dict(status="confirmed", auto=True))
        self.assertTrue(self.cli("result", iid)["deliverable"])
        self.server.monitor.scan(self.server.monitor.items())
        for invalid in ({}, dict(v, document_kind="supplement"), dict(v, bibliography={"status": "mismatch"})):
            self.store.update(iid, verification=invalid)
            self.assertFalse(self.cli("result", iid, code=4)["deliverable"])
        self.store.update(iid, verification=v, metadata_ref=dict(retraction=dict(retracted=True)))
        self.assertFalse(self.cli("result", iid, code=4)["deliverable"])
        self.server.monitor.scan(self.server.monitor.items())
        self.assertEqual(["needs_action"], [m["kind"] for m in self.server.notifier.inbox() if m["item_id"] == iid])
        path.write_bytes(b"damaged")
        self.assertFalse(self.cli("result", iid, code=1)["deliverable"])

    def test_retraction_found_during_publication_prevents_form_submit(self):
        self.enable()
        tid = self.create(DOI)["task_id"]
        iid = self.screen(tid)
        self.store.update(iid, title=TITLE)
        self.assertEqual([iid], self.pipeline.ai_auto_confirm())
        agent = self.action("publish", iid)
        page = self.scripted_form(agent)
        retracted = dict(self.record("PubMed"), retraction=dict(retracted=True))
        with patch.object(reference_check, "crossref", return_value=self.record()), \
                patch.object(reference_check, "pubmed", return_value=retracted):
            with self.assertRaisesRegex(ValueError, "撤稿"):
                agent.publish(iid)
        self.assertEqual(0, page.submit.clicks)
        self.assertFalse(self.store.get(iid).get("publish_action"))
        self.assertTrue(intake.classify(self.store.get(iid))["retracted"])
        self.assertIsNone(self.pipeline.tick_mcp_authorized())

    def test_archive_and_original_citation_disagree(self):
        fixture = test_tasks.TaskTests()
        fixture.store = self.store
        _, iid = fixture.archived()
        path = self.tmp / "文献.csv"
        with path.open("w", encoding="utf8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["doi", "title", "authors", "year"])
            writer.writerow([DOI, TITLE, "Completelydifferent, Q.", ""])
            writer.writerow([DOI, TITLE, "", 1901])
        report = self.cli("task", "create", str(path), "--mode", "local", code=4)
        self.assertEqual({"reference_mismatch": 2}, report["counts"])
        self.store.update(iid, metadata_ref=dict(retraction=dict(retracted=True)))
        report = self.create(DOI, "--mode", "local", code=4)
        self.assertTrue(report["papers"][0]["retracted"])
        self.assertEqual(0, report["done"])
        self.assertFalse(report["papers"][0].get("path"))

    def test_import_is_free_until_explicit_new_task_and_preview(self):
        self.enable()
        path = self.tmp / "清单.txt"
        path.write_text(DOI, "utf8")
        batch = self.cli("import", str(path))["batch_id"]
        old, = intake.find_batch(self.store, batch)["item_ids"]
        self.store.update(old, oa_check=dict(status="not_oa"))
        intake.next_screening(self.store, True, self.server.notifier)
        self.assertFalse(self.pipeline.ai_auto_confirm())
        self.assertFalse(self.store.get(old)["request_confirmed"])
        self.assertEqual("free", self.store.get(old)["task_mode"])
        self.check_explicit_transition(old)

    def test_standalone_oa_can_move_to_a_fresh_task(self):
        self.enable()
        with patch.object(self.pipeline, "oa_start"):
            old = self.client.post("/api/mcp/oa-fetch", {"doi": DOI})["id"]
        self.assertFalse(self.store.get(old).get("task_id"))
        self.store.update(old, oa_check=dict(status="not_oa"))
        self.check_explicit_transition(old)

    def test_oa_cli_owns_a_free_task_without_spending(self):
        self.enable()
        result = self.cli("oa", DOI, "--download")
        old = result["id"]
        self.assertEqual(("free", True, result["task_id"]),
                         (result["mode"], result["started"], self.store.get(old)["task_id"]))
        self.assertEqual(0, self.store.snapshot()["tasks"][result["task_id"]]["budget"])
        self.store.update(old, oa_check=dict(status="not_oa"))
        self.check_explicit_transition(old)

    def check_explicit_transition(self, old):
        tid = self.create(DOI, "--mode", "auto", "--budget", "20")["task_id"]
        iid = self.item_id(tid)
        self.assertNotEqual(old, iid)
        self.assertIn(old, self.store.get(iid)["prior_free_ids"])
        intake.next_screening(self.store, True, self.server.notifier)
        self.assertFalse(self.pipeline.ai_auto_confirm())
        self.assertFalse(self.store.get(iid)["request_confirmed"])
        self.approve(tid, iid)
        self.assertFalse(self.store.get(old).get("request_confirmed"))
        again = self.create(DOI, "--mode", "free", "--budget", "0", "--no-paid-download")
        self.assertFalse(self.store.snapshot()["tasks"][again["task_id"]]["item_ids"])
        self.assertEqual(tid, again["papers"][0]["owner_task"])
        self.assertFalse(again["budget"]["confirmed_unpublished"])
        self.action("publish", iid)

    def test_response_lost_before_or_after_write_is_idempotent(self):
        for after in (False, True):
            request_id = "fictional-creation-" + str(int(after))
            posted, original = [], self.client.post

            def transmit(path, body=None, **kwargs):
                if path != "/api/mcp/task":
                    return original(path, body, **kwargs)
                posted.append(body["request_id"])
                if len(posted) == 1:
                    if after:
                        original(path, body, **kwargs)
                    raise ServiceDown("simulated response loss")
                return original(path, body, **kwargs)

            with patch.object(self.client, "post", side_effect=transmit), patch("subprocess.Popen") as spawn:
                result = self.create(DOI + str(int(after)), "--request-id", request_id)
                spawn.assert_not_called()
            self.assertEqual([request_id, request_id], posted)
            self.assertEqual(request_id, result["request_id"])
            self.item_id(result["task_id"])
            self.create("10.1234/different-request", "--request-id", request_id, code=1)
        self.assertEqual(2, len(self.store.snapshot()["tasks"]))
        self.assertEqual(2, len({t["output"] for t in self.store.snapshot()["tasks"].values()}))

    def test_concurrent_requests_and_restart_keep_one_owner(self):
        body = dict(text=DOI, request_id="fixture-shared", expected_account="default", budget=30)
        with ThreadPoolExecutor(4) as executor:
            replies = list(executor.map(lambda _: tasks.create(self.store, "default", body), range(8)))
        self.assertEqual(1, len(set(replies)))
        restored = Store(self.store.root)
        self.assertEqual(replies[0], tasks.create(restored, "default", body))
        self.assertEqual(1, len(restored.snapshot()["items"]))
        with self.assertRaisesRegex(ValueError, "账户"):
            tasks.create(restored, "other", body)

    def test_export_failure_pauses_an_already_created_task(self):
        self.enable()
        self.pipeline.auto_screen = True
        with patch("ablesci.papers.delivery.export", side_effect=OSError("fixture file locked")), \
                patch.object(self.pipeline, "oa_start") as start:
            result = self.create(DOI, code=1)
            self.assertTrue(result["paused"])
            tid = result["task_id"]
            tasks.background(self.store, "default", self.server.notifier)
            self.assertIsNone(intake.next_screening(self.store))
            self.assertFalse(self.pipeline.ai_auto_confirm())
            start.assert_not_called()
        self.pipeline.auto_screen = False
        self.cli("task", "export", tid)
        self.assertEqual(self.item_id(tid), intake.next_screening(self.store))

    def test_batch_edits_and_changed_archive_update_real_progress(self):
        tid = self.create(DOI)["task_id"]
        iid = self.item_id(tid)
        self.store.update(iid, oa_check=dict(status="not_oa"))
        pre = self.cli("task", "export", tid)
        self.assertEqual({"screening": 1}, pre["counts"])
        intake.next_screening(self.store, True, self.server.notifier)
        tasks.background(self.store, "default", self.server.notifier)
        folder = Path(pre["output"])
        current = self.cli("task", "status", tid, code=4)
        self.assertEqual({"needs_points": 1}, current["counts"])
        self.assertEqual(current["counts"], self.cli("task", "list")["tasks"][0]["counts"])
        self.assertEqual(current["counts"], json.loads((folder / "manifest.json").read_text("utf8"))["counts"])
        path = folder / "下载报告.md"
        path.unlink()
        self.assertTrue(self.cli("task", "status", tid, code=4)["update_pending"])
        tasks.background(self.store, "default", self.server.notifier)
        data = path.read_bytes() + b"PERSONAL EDIT"
        path.write_bytes(data)
        self.cli("task", "export", tid, code=1)
        self.assertTrue(self.cli("task", "status", tid, code=1)["export_error"])
        self.assertEqual(data, path.read_bytes())

    def test_archive_corruption_is_not_hidden_by_an_old_manifest(self):
        fixture = test_tasks.TaskTests()
        fixture.store = self.store
        fixture.archived()
        report = self.create(DOI, "--mode", "local")
        tid = report["task_id"]
        record = local_library.lookup(self.store.root, DOI)
        path = local_library.resolve_pdf(self.store.root, record)
        path.write_bytes(path.read_bytes() + b"fixture-changed")
        tasks.background(self.store, "default", self.server.notifier)
        self.assertEqual(0, self.cli("task", "status", tid, code=4)["done"])
        self.assertEqual(0, self.cli("task", "list")["tasks"][0]["done"])
        manifest = Path(report["output"]) / "manifest.json"
        self.assertEqual(0, json.loads(manifest.read_text("utf8"))["done"])
        copy, = manifest.parent.rglob("*.pdf")
        self.assertEqual(record["sha256"], hashlib.sha256(copy.read_bytes()).hexdigest())

    def test_new_budget_does_not_authorize_the_increase(self):
        self.enable(20)
        tid = self.create(DOI, "--budget", "20", "--max-reward", "10")["task_id"]
        iid = self.screen(tid)
        self.assertEqual([iid], self.pipeline.ai_auto_confirm())
        with self.assertRaises(PreconditionError):
            self.server.agent.reserve_publication(iid, "default", 20, "5d", {}, 500)
        self.assertEqual({"task_budget": 1}, self.cli("task", "status", tid, code=4)["counts"])
        args = ("task", "budget", tid, "--max-reward")
        self.assertEqual({"task_budget": 1}, self.cli(*args, "15", "--confirmed", code=4)["counts"])
        result = self.cli(*args, "20", "--confirmed", code=4)
        self.assertEqual({"needs_points": 1}, result["counts"])
        self.assertFalse(self.store.get(iid)["publish_blocked"])
        self.assertFalse(self.pipeline.ai_auto_confirm())
        self.assertIsNone(self.pipeline.tick_mcp_authorized())
        preview = self.cli("confirm", tid, "--ids", iid)
        self.assertEqual(20, preview["estimated_points"])

    def test_inbox_preserves_identity_revisions_and_accounts(self):
        n = self.server.notifier
        message = "未获得完整文件，请核对原始文献。"
        a, b, other = [self.store.add("Fictional " + str(k), "10.1234/id" + str(k),
                                      account_id="other" if k == 2 else "default") for k in range(3)]
        for iid in (a, b, b, other):
            n.to_inbox("needs_action", "publish:" + iid + ":missing", "待核对", message)
        shown = self.cli("inbox")
        self.assertEqual([a, b], [r["id"] for r in shown["results"]])
        first, second = shown["results"]
        n.to_inbox("needs_action", "publish:" + b + ":missing", "待核对", message + "另有经费等待确认。")
        self.assertEqual(0, self.cli("inbox", "--ack-seq", str(second["seq"]))["acknowledged"])
        self.assertEqual(1, self.cli("inbox", "--ack-seq", str(first["seq"]))["acknowledged"])
        self.assertEqual(0, self.cli("inbox", "--ack-seq", str(n.inbox(active="other")[0]["seq"]))["acknowledged"])
        self.assertEqual(1, len(n.inbox(active="other")))
        self.assertEqual(1, self.cli("inbox")["unread"])

    def test_next_batch_cannot_hide_unsent_announcement(self):
        first = self.create(DOI)["task_id"]
        second = self.create(DOI + "b")["task_id"]
        self.store.update(self.item_id(first), oa_check=dict(status="not_oa"))
        notifier = MagicMock()
        notifier.notify.side_effect = OSError("temporary inbox fault")
        with self.assertRaises(OSError):
            intake.next_screening(self.store, True, notifier)
        restored = Store(self.store.root)
        notifier = MagicMock()
        iid = self.item_id(second)
        self.assertEqual(iid, intake.next_screening(restored, True, notifier))
        restored.update(iid, oa_check=dict(status="not_oa"))
        intake.next_screening(restored, True, notifier)
        intake.next_screening(restored, True, notifier)
        self.assertEqual(["batch:" + first, "batch:" + second], [c.args[1] for c in notifier.notify.call_args_list])

    def test_delimiters_and_line_numbers_and_batch_limit(self):
        text = ("（10.1234/one）\n\n10.1234/two(21)007。\nhttps://doi.org/10.1234/three?utm_source=f\n"
                "10.1234/four，10.1234/five")
        report = self.cli("task", "create", text, "--mode", "local", code=4)
        self.assertEqual(["10.1234/one", "10.1234/two(21)007", "10.1234/three", ""],
                         [p["doi"] for p in report["papers"]])
        self.assertEqual([1, 3, 4, 5], [p["source_line"] for p in report["papers"]])
        self.assertEqual("needs_reference", report["papers"][-1]["status"])
        before = self.store.snapshot()
        self.create("\n".join("10.1234/demo" + str(i) for i in range(201)), "--mode", "local", code=1)
        self.assertEqual(before, self.store.snapshot())

    def test_actual_free_source_drives_version(self):
        path = self.tmp / "test.pdf"
        first = dict(url="https://one.example/pub.pdf", source="fixture1", version="publishedVersion")
        second = dict(url="https://two.example/accepted.pdf", source="fixture2", version="acceptedVersion")
        info = dict(candidates=[first, second], version=first["version"], oa_status="green", manual_url=first["url"],
                    lookup_ok=True, is_oa=True, attempts=[], license=None)

        def browser(url, dest, *args, **kwargs):
            self.assertEqual(second["url"], url)
            pdf(dest, text=FRONT, pages=4)
            return dest.stat().st_size

        def http(url, *args):
            code = 429 if url == first["url"] else 403
            raise oa_fetch.OAError("HTTP " + str(code), status=code)

        with patch.object(oa_fetch, "find_oa_locations", return_value=info), \
                patch.object(oa_fetch, "discover_landing", return_value=([], [])), patch.object(oa_fetch, "_get", side_effect=http):
            result = oa_fetch.fetch_open_access(DOI, path, browser=browser, prefer_published=True)
        self.assertEqual(("downloaded", "acceptedVersion"), (result["status"], result["version"]))

    def test_unchanged_background_skip_still_notices_external_changes(self):
        tid = self.create(DOI, "--mode", "local")["task_id"]
        for _ in range(2):
            tasks.background(self.store, "default", self.server.notifier)
        with patch.object(tasks, "report", wraps=tasks.report) as reporter:
            tasks.background(self.store, "default", self.server.notifier)
            reporter.assert_not_called()
            task = self.store.snapshot()["tasks"][tid]
            path = Path(task["output"]) / "下载报告.md"
            path.write_text("manually changed", encoding="utf8")
            tasks.background(self.store, "default", self.server.notifier)
            self.assertEqual(1, reporter.call_count)
            self.assertEqual("manually changed", path.read_text("utf8"))
        self.assertTrue(self.cli("task", "status", tid, code=1)["export_error"])

    def test_read_only_status_has_one_request_no_zotero_probe_or_write(self):
        self.store.add("Old test", DOI, source="website", owned=True, assist_url=hp.URL,
                       website_status="已完结", completed_at="2020-01-01T00:00:00+00:00")
        before = self.store.file.read_bytes()
        with patch.object(self.client, "_send", wraps=self.client._send) as calls, \
                patch("ablesci.papers.zotero_bridge.status") as probe:
            self.assertEqual(1, self.cli("status")["papers"])
            self.assertEqual(["/api/status"], [c.args[0] for c in calls.call_args_list])
            probe.assert_not_called()
        self.assertEqual(before, self.store.file.read_bytes())


class NoPaidDownload(hp.DownloadHarness, unittest.TestCase):
    def test_force_preference_falls_back_to_ordinary_line(self):
        tid = tasks.create(self.store, "default", dict(text=DOI, mode="auto", no_paid_download=True))
        self.item, = self.store.snapshot()["tasks"][tid]["item_ids"]
        self.detail_doi = DOI
        self.store.update(self.item, source="website", account_id="default", assist_url=hp.URL + "test",
                          owned=True, website_status="待确认", request_confirmed=True)
        self.store.update_account("default", points=100)
        self.prefs(download_highspeed="force", download_highspeed_chosen=True, rules_version=RULES_VERSION)
        self.outcomes = ["complete"]
        _, error = self.run_download()
        self.assertFalse(error)
        self.assertEqual([], self.clicked)
        self.assertTrue(self.waits)
        self.agent.save_download.assert_called_once()
