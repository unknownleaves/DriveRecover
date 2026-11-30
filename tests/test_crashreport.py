"""Crash detection and problem reports (no network, temp folders only).
Run: python -m unittest tests/test_crashreport.py -v"""
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from driverecover import crashreport as cr  # noqa: E402


class CrashReport(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="dr-cr-")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def dead_session(self, **kw):
        s = dict({"pid": 4_000_000, "started": 1_764_470_000, "version": "1.10.0", "admin": True,
                  "args": ["--elevated-restart", "--page", "free"]}, **kw)
        with open(os.path.join(cr._dir(self.d), f"session-{s['pid']}.json"), "w") as f:
            json.dump(s, f)

    def test_crashed_run_is_reported_once(self):
        self.dead_session()
        found = cr.begin(self.d, "1.10.1", False, [])
        self.assertEqual(len(found), 1)
        self.assertIn("after Allow access", found[0]["detail"])
        cr.end(self.d)
        self.assertEqual(cr.begin(self.d, "1.10.1", False, []), [])   # not reported again
        cr.end(self.d)

    def test_clean_exit_is_not_a_crash(self):
        cr.begin(self.d, "1.10.1", False, [])
        cr.end(self.d)
        self.assertEqual(cr.previous_problems(self.d), [])

    def test_running_instance_is_not_a_crash(self):
        self.dead_session(pid=os.getpid())
        self.assertEqual(cr.previous_problems(self.d), [])

    def test_recorded_problem_until_dismissed(self):
        cr.record_problem(self.d, "DriveRecover's window didn't open after Allow access", "x")
        self.assertEqual(cr.previous_problems(self.d)[0]["title"],
                         "DriveRecover's window didn't open after Allow access")
        cr.dismiss(self.d)
        self.assertEqual(cr.previous_problems(self.d), [])

    def test_redaction(self):
        home = os.path.expanduser("~")
        t = cr.redact(f"open http://127.0.0.1:5/#t=AbCdEf123456789 path {home}/Documents "
                      "net use \\\\srv\\s /user:bob token: ZZZZZZZZZZZZ")
        self.assertNotIn("AbCdEf123456789", t)
        self.assertNotIn("ZZZZZZZZZZZZ", t)
        self.assertNotIn("bob", t)
        if len(home) > 2:
            self.assertNotIn(home, t)

    def test_issue_link_short_and_keeps_newest_lines(self):
        log = os.path.join(self.d, "DriveRecover.log")
        with open(log, "w") as f:
            f.write("".join(f"line {i:05d} something happened here\n" for i in range(5000)))
        rep = cr.build("1.10.1", log, [{"when": 1, "title": "DriveRecover closed unexpectedly"}])
        u = cr.issue_url(rep, [{"title": "DriveRecover closed unexpectedly"}])
        self.assertLessEqual(len(u), cr.URL_MAX)
        body = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)["body"][0]
        self.assertIn("line 04999", body)
        self.assertIn("## System", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
