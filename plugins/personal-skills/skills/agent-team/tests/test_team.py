"""Run: python3 -m unittest discover -s tests   (a few seconds, no network, temporary state only)"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCRIPT = str(Path(__file__).resolve().parents[1] / "scripts" / "team.py")


class TeamTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.env = dict(os.environ, AGENT_TEAMS_HOME=self.dir.name, AGENT_TEAM="t", PYTHONIOENCODING="utf-8")
        self.ok("init", "--goal", "测试目标", "--via", "t3", "--address", "thread-lead")
        self.ok("member", "a", "--via", "t3", "--address", "thread-a")
        self.ok("member", "b")

    def run_cli(self, *args, stdin=None):
        return subprocess.run([sys.executable, SCRIPT, *map(str, args)], env=self.env, input=stdin,
                              capture_output=True, text=True, encoding="utf-8", timeout=60)

    def ok(self, *args, **kw):
        r = self.run_cli(*args, **kw)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def code(self, expected, *args):
        r = self.run_cli(*args)
        self.assertEqual(r.returncode, expected, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def state(self):
        return json.loads(self.ok("status", "--json"))

    def test_parallel_claims_never_share_a_task(self):
        for i in range(12):
            self.ok("member", f"w{i}")
        for i in range(8):
            self.ok("add", f"task {i}")
        with ThreadPoolExecutor(12) as pool:
            codes = [r.returncode for r in pool.map(lambda i: self.run_cli("claim", "--me", f"w{i}"), range(12))]
        self.assertEqual(sorted(codes), [0] * 8 + [3] * 4)
        owners = [t["owner"] for t in self.state()["tasks"]]
        self.assertEqual(len(set(owners)), 8)

    def test_dependencies_results_and_wake_hint(self):
        self.ok("add", "schema")
        self.ok("add", "api", "--needs", "1", "--for", "a")
        self.assertIn("waits for #1", self.code(3, "claim", "2", "--me", "a"))
        self.ok("claim", "1", "--me", "b")
        out = self.ok("done", "1", "--me", "b", "--text", "schema in db/schema.sql")
        self.assertIn("#2 api is now ready", out)
        self.assertIn("threadId=thread-a", out)
        self.assertIn("schema in db/schema.sql", self.ok("claim", "--me", "a"))

    def test_unstarted_member_is_reported_to_the_lead(self):
        self.ok("member", "late", "--via", "t3")
        out = self.ok("send", "late", "--me", "a", "--text", "x")
        self.assertIn("late is not started yet. wake lead: t3_thread_send threadId=thread-lead", out)
        self.ok("member", "late", "--address", "thread-late")
        self.assertIn("wake late: t3_thread_send threadId=thread-late", self.ok("send", "late", "--me", "a", "--text", "x"))

    def test_reserved_and_one_task_at_a_time(self):
        self.ok("add", "open")
        self.ok("add", "for b", "--for", "b")
        self.assertIn("reserved for b", self.code(3, "claim", "2", "--me", "a"))
        self.assertIn("#2", self.ok("claim", "--me", "b"))
        self.assertIn("still hold #2", self.code(1, "claim", "--me", "b"))

    def test_overlapping_files_do_not_run_together(self):
        self.ok("add", "one", "--files", "src/api/**")
        self.ok("add", "two", "--files", "./src/api/user.py")
        self.ok("add", "three", "--files", "src/api2", "docs")
        self.ok("claim", "--me", "a")
        self.assertIn("same files as unfinished #1", self.code(3, "claim", "2", "--me", "b"))
        self.assertIn("#3", self.ok("claim", "--me", "b"))
        self.ok("block", "1", "--me", "a", "--text", "half edited")
        self.ok("done", "3", "--me", "b", "--text", "ok")
        self.code(3, "claim", "--me", "b")
        for bad in ("/etc", "../x", "src/*.py"):
            self.code(1, "add", "bad", "--files", bad)

    def test_lost_task_cannot_be_overwritten(self):
        self.ok("add", "x")
        self.ok("claim", "--me", "a")
        self.code(1, "reopen", "1", "--me", "b")
        self.ok("reopen", "1", "--me", "lead", "--for", "b", "--text", "a stopped responding")
        self.assertIn("not yours any more", self.code(1, "done", "1", "--me", "a", "--text", "late"))
        self.assertIn("a stopped responding", self.ok("claim", "--me", "b"))

    def test_messages(self):
        self.assertIn("thread-a", self.ok("send", "a", "--me", "b", "--text", "-", stdin="接口改了 `x` $HOME\n第二行"))
        self.assertIn("接口改了 `x` $HOME\n第二行", self.ok("inbox", "--me", "a"))
        self.assertIn("no new messages", self.ok("inbox", "--me", "a"))
        self.ok("send", "all", "--me", "lead", "--text", "hi")
        self.assertEqual({m["recipient"] for m in self.state()["messages"] if m["sender"] == "lead"}, {"a", "b"})
        self.assertIn("members: a, b, lead", self.code(1, "send", "zoe", "--me", "a", "--text", "x"))

    def test_message_limit_spares_the_lead(self):
        self.env["AGENT_TEAM"] = "small"
        self.ok("init", "--goal", "g", "--max-messages", "2")
        self.ok("member", "a")
        for _ in range(2):
            self.ok("send", "lead", "--me", "a", "--text", "x")
            self.ok("send", "a", "--me", "lead", "--text", "x")
        self.assertIn("message limit", self.code(1, "send", "lead", "--me", "a", "--text", "x"))
        self.ok("send", "a", "--me", "lead", "--text", "x")

    def test_wait_wakes_for_mail_and_close(self):
        self.code(3, "wait", "--me", "b", "--timeout", "0.1")
        with ThreadPoolExecutor(1) as pool:
            waiting = pool.submit(self.run_cli, "wait", "--me", "b", "--timeout", "30")
            time.sleep(0.5)
            start = time.monotonic()
            self.ok("send", "b", "--me", "a", "--text", "x")
            self.assertIn("1 new message", waiting.result().stdout)
            self.assertLess(time.monotonic() - start, 5)
        self.ok("inbox", "--me", "b")
        self.code(1, "close", "--me", "a")
        self.ok("close", "--me", "lead")
        self.assertIn("closed", self.ok("wait", "--me", "b", "--timeout", "0.1"))
        self.assertIn("closed", self.code(3, "claim", "--me", "b"))

    def test_close_refuses_running_work_and_cancel_reports_stuck(self):
        self.ok("add", "x")
        self.ok("add", "y", "--needs", "1")
        self.assertIn("#2", self.ok("cancel", "1", "--me", "lead"))
        self.ok("add", "z")
        self.ok("claim", "--me", "a")
        self.assertIn("still running: #3", self.code(1, "close", "--me", "lead"))

    def test_bad_names_and_duplicate_team(self):
        self.code(1, "init", "--goal", "again")
        self.code(1, "status", "--team", "../x")
        self.code(1, "status", "--team", "missing")
        self.assertIn("t (open)", self.ok("list"))


if __name__ == "__main__":
    unittest.main()
