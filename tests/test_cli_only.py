"""The command-line-only edition: no window, the CLI reads the per-run token from data/.token, Edge as browser fallback."""
import contextlib
import io
import json
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path
from urllib.request import urlopen

from ablesci.cli import kytdl
from ablesci.system import runtime_paths
from ablesci.server.app import make_server
from ablesci.cli.kytdl_client import Client, ServiceDown
from tests.helpers import add_batch, start, stop


class TokenFileTests(unittest.TestCase):
    @staticmethod
    def write(folder, text):
        path = Path(folder) / "other.token"
        path.write_text(text, encoding="utf-8")
        return path

    def test_server_writes_the_token_and_the_client_uses_it(self):
        with tempfile.TemporaryDirectory() as folder:
            server = make_server(0, folder, start_monitor=False, auto_screen=False)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                base = "http://127.0.0.1:%d" % server.server_port
                token = (Path(folder) / ".token").read_text(encoding="utf-8")
                self.assertGreater(len(token), 30)
                page = urlopen(base).read().decode()
                self.assertNotIn(token, page)            # the root page no longer hands out the token
                self.assertIn("kytdl", page)
                client = Client(base, token_path=Path(folder) / ".token")
                client.post("/api/monitor", {"enabled": False})   # accepted with the file token (a wrong token is refused)
                with self.assertRaises(Exception):
                    Client(base, token_path=self.write(folder, "wrong")).post("/api/monitor", {"enabled": False})
            finally:
                server.shutdown()
                server.server_close()
                server.agent.commands.put(("close", None, None))
                server.agent.thread.join(timeout=2)

    def test_missing_token_file_means_service_down(self):
        with tempfile.TemporaryDirectory() as folder:
            client = Client("http://127.0.0.1:1", token_path=Path(folder) / ".token")
            with self.assertRaises(ServiceDown):
                client.token()


class BrowserChoiceTests(unittest.TestCase):
    def test_chrome_then_edge_then_playwright_chromium(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            env = {"PROGRAMFILES": str(root / "pf"), "LOCALAPPDATA": str(root / "la")}
            self.assertIsNone(runtime_paths.installed_channel(env))
            edge = root / "pf" / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            edge.parent.mkdir(parents=True)
            edge.write_bytes(b"")
            self.assertEqual("msedge", runtime_paths.installed_channel(env))
            chrome = root / "la" / "Google" / "Chrome" / "Application" / "chrome.exe"
            chrome.parent.mkdir(parents=True)
            chrome.write_bytes(b"")
            self.assertEqual("chrome", runtime_paths.installed_channel(env))


class CommandTests(unittest.TestCase):
    def run_cli(self, argv, client=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = kytdl.main(argv + ["--json"], client)
        return code, json.loads(out.getvalue())

    def test_doctor_reports_each_check(self):
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(kytdl, "ROOT", Path(tmp)):
            code, data = self.run_cli(["doctor"], client=object())
        self.assertEqual({"python", "packages", "browser", "data_folder"}, {r["check"] for r in data["checks"]})
        self.assertEqual(0 if data["ok"] else 1, code)

    def test_stop_when_not_running_is_fine(self):
        with tempfile.TemporaryDirectory() as folder:
            code, data = self.run_cli(["stop"], client=Client("http://127.0.0.1:1", token_path=Path(folder) / ".token"))
            self.assertEqual((0, False), (code, data["running"]))

    def test_email_sets_only_the_contact_address(self):
        class FakeClient:
            def __init__(self):
                self.posts = []

            def post(self, path, body=None):
                self.posts.append((path, body))
                return dict(ok=True)

            def state(self):
                return dict(preferences=dict(oa_contact_email="x@example.org"))

        client = FakeClient()
        code, data = self.run_cli(["email", "x@example.org"], client=client)
        self.assertEqual((0, True), (code, data["email_set"]))
        self.assertEqual([("/api/pipeline", {"oa_contact_email": "x@example.org"})], client.posts)
        code, data = self.run_cli(["email"], client=client)
        self.assertEqual((0, True), (code, data["email_set"]))

    def test_before_ai_on_only_login_and_ai_on_are_listed(self):
        class FakeClient:
            def post(self, path, body=None):
                return dict(account=[dict(kind="no_session", reason="未检测到科研通登录")],
                            setup=[dict(kind="raise_mode_ask", reason="x"), dict(kind="oa_contact_email", reason="y")])

        rows = kytdl.needs_user(FakeClient(), dict(settings={}))
        self.assertEqual(["ai_takeover_off", "no_session"], [r["kind"] for r in rows])
        self.assertEqual("kytdl login", rows[1]["next"])

    def test_removed_parts_are_gone(self):
        root = Path(kytdl.__file__).resolve().parents[2]
        for name in ("mcp_server.py", "tray.py", "launcher.py", "app.js", "index.html"):
            self.assertFalse((root / name).exists(), name)
        self.assertEqual([], sorted(p.name for p in root.glob("*.py")))   # code lives in ablesci/, not the root
        requirements = (root / "requirements.txt").read_text(encoding="utf-8").lower()
        for package in ("mcp", "pystray", "pillow"):
            self.assertNotIn(package + ">", requirements)
            self.assertNotIn(package + "=", requirements)


class SpendingCommandTests(unittest.TestCase):
    """Check CLI arguments against the actual preview and confirmation routes, without a website worker."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.server = start(folder.name, permission=True)
        self.addCleanup(stop, self.server)
        self.server.monitor.close()
        self.server.pipeline.close()
        self.assertFalse(self.server.pipeline.thread.is_alive())
        self.store = self.server.store
        self.client = Client(f"http://127.0.0.1:{self.server.server_port}", self.store.root / ".token")

    def run_cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = kytdl.main([*args, "--json"], self.client)
        return code, json.loads(out.getvalue())

    def test_zero_daily_cap_cannot_enable_or_expand_takeover(self):
        before = self.store.snapshot()["preferences"]
        for flags in ([], ["--confirmed"]):
            code, result = self.run_cli("ai", "on", "--daily-cap", "0", *flags)
            self.assertEqual(1, code)
            self.assertIn("每日", result["error"])
            self.assertNotIn("rules", result)
            self.assertEqual(before, self.store.snapshot()["preferences"])

    def test_blank_selection_and_unmatched_override_never_confirm_the_batch(self):
        first, second = add_batch(self.server, count=2)
        for flags in (["--ids", ""], ["--ids", ","], ["--ids", first + ","],
                      ["--reward", "missing=10"], ["--ids", first, "--reward", second + "=20"],
                      ["--reward", "0"], ["--reward", "10", "--reward", "80"]):
            with self.subTest(flags=flags):
                code, result = self.run_cli("confirm", "B1", *flags, "--confirmed")
                self.assertEqual((1, False), (code, result["ok"]))
                self.assertFalse(any(self.store.get(i)["request_confirmed"] for i in (first, second)))

    def test_uniform_reward_overrides_previous_reward_only_on_recommended_rows(self):
        first, second, excluded = add_batch(self.server)
        self.store.update(first, request_reward=80)
        self.store.update(excluded, oa_check=dict(status="found"))
        args = ("confirm", "B1", "--reward", "10")
        code, preview = self.run_cli(*args)
        self.assertEqual((0, 20), (code, preview["estimated_points"]))
        self.assertEqual({first: 10, second: 10}, {r["id"]: r["reward"] for r in preview["papers"]})
        self.assertFalse(self.store.get(first)["request_confirmed"])
        code, done = self.run_cli(*args, "--preview-id", preview["preview_id"], "--confirmed")
        self.assertEqual((0, 2, 20), (code, done["confirmed"], done["estimated_points"]))
        self.assertEqual([10, 10], [self.store.get(i)["request_reward"] for i in (first, second)])
        self.assertFalse(self.store.get(excluded)["request_confirmed"])

    def test_item_overrides_take_priority_with_or_without_explicit_selection(self):
        first, second = add_batch(self.server, count=2)
        for selection in ([], ["--ids", first + ", " + second]):
            for amounts in (["20", second + "=30"], [second + "=30", "20"]):
                code, preview = self.run_cli("confirm", "B1", *selection, "--reward", amounts[0], "--reward", amounts[1])
                self.assertEqual((0, 50), (code, preview["estimated_points"]))
                self.assertEqual({first: 20, second: 30}, {r["id"]: r["reward"] for r in preview["papers"]})

    def test_wrong_paper_reward_does_not_requeue_or_reuse_the_old_amount(self):
        first, second = add_batch(self.server, count=2)
        self.store.update(first, request_confirmed=True, request_reward=80, status="attention",
                          publish_check=dict(kind="min_reward_raised", min_reward=100))
        before = self.store.get(first)
        code, _ = self.run_cli("confirm", first, "--reward", second + "=10", "--confirmed")
        self.assertEqual(1, code)
        self.assertEqual(before, self.store.get(first))
        code, preview = self.run_cli("confirm", first, "--reward", "100")
        self.assertEqual(before, self.store.get(first))
        code, result = self.run_cli("confirm", first, "--reward", "100", "--preview-id", preview["preview_id"], "--confirmed")
        self.assertEqual((0, 100), (code, result["estimated_points"]))
        self.assertEqual(100, self.store.get(first)["request_reward"])


class WatchTests(unittest.TestCase):
    """2026-11-10 (user): the AI should interact with the tool instead of waiting blindly: one line per change."""

    class SteppingClient:
        """Each state() call returns the next snapshot; the last one repeats."""
        def __init__(self, snapshots):
            self.snapshots, self.calls, self.posts = snapshots, 0, []

        def state(self):
            snap = self.snapshots[min(self.calls, len(self.snapshots) - 1)]
            self.calls += 1
            return snap

        def post(self, path, body=None, timeout=None):
            self.posts.append((path, body))
            if path == "/api/mcp/task":
                issues = self.snapshots[0]["items"][0]["stage"] == "attention"
                papers = [dict(number=1, id="a", origin="existing" if issues else "new",
                               status="attention" if issues else "screening"),
                          dict(number=2, id="b", origin="new", status="screening")]
                return dict(ok=True, batch_id="b1", task_id="b1", papers=papers, budget={}, mode="auto",
                            running=1 if issues else 2, needs_action=int(issues))
            if path == "/api/mcp/result":
                return dict(local_path="D:/x/%s.pdf" % body["id"])
            return dict(ok=True)

    @staticmethod
    def snap(a_stage, b_stage, b_check=None, phase="requesting"):
        items = [dict(id="a", doi="10.1/a", title="Paper A", stage=a_stage, request_confirmed=True, batch_id="b1"),
                 dict(id="b", doi="10.1/b", title="Paper B", stage=b_stage, request_confirmed=True, batch_id="b1",
                      note="stopped", publish_check=b_check or {})]
        return dict(items=items, batches=[dict(id="b1", phase=phase, items=[dict(id="a"), dict(id="b")])], settings={})

    def test_one_line_per_change_errors_carry_next_and_done_carries_path(self):
        client = self.SteppingClient([
            self.snap("submitted", "queued"),
            self.snap("fulfilled", "attention", dict(kind="min_reward_raised", min_reward=30)),
            self.snap("done", "attention", dict(kind="min_reward_raised", min_reward=30)),
        ])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), unittest.mock.patch("time.sleep"):
            code = kytdl.main(["watch", "b1", "--json", "--interval", "2"], client)
        lines = [json.loads(l) for l in out.getvalue().splitlines() if l.strip()]
        events = [(e["id"], e["status"]) for e in lines if e.get("event") == "paper"]
        self.assertEqual([("a", "waiting_answer"), ("b", "queued"), ("a", "downloading"), ("b", "needs_person"), ("a", "done")], events)
        stop = next(e for e in lines if e.get("status") == "needs_person")
        self.assertEqual(("min_reward_raised", 30), (stop["reason"], stop["site_min_reward"]))
        self.assertIn("kytdl confirm b --reward", stop["next"])
        done = next(e for e in lines if e.get("status") == "done")
        self.assertEqual("D:/x/a.pdf", done["path"])
        self.assertEqual("needs_attention", lines[-1]["event"])
        self.assertEqual(["b"], lines[-1]["needs"])
        self.assertEqual(4, code)                                   # a paper needs a decision (not an error)

    def test_a_new_note_without_a_status_change_is_reported(self):
        def snap(note):
            data = self.snap("done", "queued")
            data["items"][1]["note"] = note
            return data
        client = self.SteppingClient([snap(""), snap("lookup returned empty, retry in 5 minutes"), self.snap("done", "done")])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), unittest.mock.patch("time.sleep"):
            kytdl.main(["watch", "b1", "--json"], client)
        notes = [e.get("note") for e in map(json.loads, out.getvalue().splitlines()) if e.get("id") == "b"]
        self.assertIn("lookup returned empty, retry in 5 minutes", notes)

    def test_watch_rechecks_early_delivery_when_the_last_paper_finishes(self):
        client = self.SteppingClient([self.snap("done", "queued"), self.snap("done", "submitted"),
                                      self.snap("done", "done")])
        client.post = unittest.mock.Mock(side_effect=[dict(local_path="first.pdf"), dict(local_path=""),
                                                      dict(local_path="last.pdf")])
        with contextlib.redirect_stdout(io.StringIO()) as out, unittest.mock.patch("time.sleep"):
            code = kytdl.main(["watch", "b1", "--json"], client)
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(["done", "file_unavailable"], [e["status"] for e in lines if e.get("id") == "a"])
        self.assertEqual((4, ["a"], {"done": 1, "file_unavailable": 1}),
                         (code, lines[-1]["needs"], lines[-1]["counts"]))
        self.assertEqual(3, client.post.call_count)

    def test_watch_cannot_report_success_when_the_result_service_stops(self):
        client = self.SteppingClient([self.snap("done", "done")])
        client.post = unittest.mock.Mock(side_effect=ServiceDown("offline"))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = kytdl.main(["watch", "b1", "--json"], client)
        self.assertEqual(2, code)
        self.assertEqual("service_not_running", json.loads(out.getvalue())["reason"])

    def test_watch_does_not_silently_drop_a_disappearing_paper(self):
        last = self.snap("done", "queued")
        last["items"].pop()
        client = self.SteppingClient([self.snap("queued", "queued"), last])
        with contextlib.redirect_stdout(io.StringIO()) as out, unittest.mock.patch("time.sleep"):
            code = kytdl.main(["watch", "b1", "--json"], client)
        self.assertEqual(1, code)
        self.assertIn("不可见", json.loads(out.getvalue().splitlines()[-1])["error"])

    def test_get_no_wait_keeps_existing_items_that_need_attention(self):
        client = self.SteppingClient([self.snap("attention", "queued")])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = kytdl.main(["get", "10.1234/fictional", "--no-wait", "--json"], client)
        reply = json.loads(out.getvalue())
        self.assertEqual((4, "needs_action", "b1", "attention", 1),
                         (code, reply["code"], reply["batch_id"], reply["papers"][0]["status"], reply["count"]))
        self.assertEqual(["result", "a", "--json"], reply["next_actions"][0]["args"])

    def test_get_no_wait_returns_the_batch_at_once(self):
        client = self.SteppingClient([self.snap("queued", "queued")])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = kytdl.main(["get", "10.1/a", "--no-wait", "--json"], client)
        data = json.loads(out.getvalue())
        self.assertEqual((0, "b1"), (code, data["batch_id"]))
        self.assertIn("kytdl task watch b1", data["next"])
        self.assertEqual(1, client.calls)  # startup check, no polling
        self.assertEqual(["/api/mcp/task"], [path for path, _ in client.posts])

    def test_unknown_target_is_a_clear_error(self):
        client = self.SteppingClient([self.snap("queued", "queued")])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(1, kytdl.main(["watch", "nope", "--json"], client))
        self.assertIn("nope", json.loads(out.getvalue())["error"])


if __name__ == "__main__":
    unittest.main()
