"""The block at the end of `agent-kit run`, in runs.jsonl and in `status`. Run: python3 -m unittest tests.test_run_summary"""
import io
import json
import os
import sys
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from test_failure_states import Repo, Tracker  # noqa: E402
from agentkit import cli, config, doctor, parallel, report, summary  # noqa: E402
from agentkit.loop import GaveUp, Run  # noqa: E402
from agentkit.util import read_jsonl, write_json  # noqa: E402


class Touched(Repo):
    def test_every_set_stamps_touched(self):
        r = Run(self.cfg, 3)
        t0 = int(time.time())
        r.set(status="queued")
        self.assertGreaterEqual(Run(self.cfg, 3)["touched"], t0)


class RunEnd(Repo):
    def old(self, n, **state):
        d = config.runs_dir(self.cfg) / str(n)
        write_json(d / "state.json", {"number": n, "key": f"#{n}", "touched": 1, **state})

    def go(self, passes, **kw):
        lp = self.loop()
        lp._passes = passes
        with redirect_stderr(io.StringIO()) as err:
            code = lp.run(**kw)
        self.log = err.getvalue()
        return code

    def rows(self):
        return read_jsonl(config.runs_dir(self.cfg) / config.RUNS_LOG)

    def test_block_lists_only_runs_touched_by_this_run(self):
        self.old(3, status="done")
        self.old(4, status="failed", failure={"reason": "old"})

        def passes(*a, **k):
            Run(self.cfg, 7).set(key="#7", status="done")
            Run(self.cfg, 8).set(key="#8", status="stale", stale=[{"action": "stale", "point": "pick", "evidence": "gone"}])
            return 0
        self.assertEqual(self.go(passes), 0)
        self.assertIn("run summary:\n[agent-kit]   Done: #7 merged\n[agent-kit]   Not done: #8 (stale: gone)\n", self.log)
        self.assertNotIn("#3", self.log)
        self.assertNotIn("#4", self.log)
        row = self.rows()[-1]
        self.assertEqual((row["exit"], [x["number"] for x in row["summary"]["done"]]), (0, [7]))
        self.assertGreaterEqual(row["end"], row["ts"])

    def test_block_also_when_wait_gives_up(self):
        def passes(*a, **k):
            Run(self.cfg, 7).set(key="#7", status="questions", questions=[{"items": ["a?"]}])
            raise GaveUp("gh down")
        self.assertEqual(self.go(passes, wait=True), 1)
        self.assertIn("Needs you: #7 answer 1 question", self.log)
        self.assertEqual(self.rows()[-1]["exit"], 1)

    def test_a_refused_run_still_ends_with_the_block_and_a_row(self):
        lp = self.loop()
        lp._refused = lambda: True
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(lp.run(), 2)
        self.assertIn("run summary: no tickets touched", err.getvalue())
        self.assertEqual(self.rows()[-1]["exit"], 2)

    def test_a_broken_summary_never_hides_the_run_error(self):
        def passes(*a, **k):
            raise KeyError("the real error")
        lp = self.loop()
        lp._passes = passes
        with mock.patch("agentkit.summary.build", side_effect=ValueError("bad state")), self.assertRaises(KeyError), \
                redirect_stderr(io.StringIO()) as err:
            lp.run()
        self.assertIn("run summary failed: bad state", err.getvalue())

    def test_nothing_touched_says_so(self):
        self.go(lambda *a, **k: 0)
        self.assertIn("run summary: no tickets touched", self.log)

    def test_no_block_in_a_dry_run_or_a_parallel_child(self):
        self.go(lambda *a, **k: 0, dry=True)
        with mock.patch.dict(os.environ, {parallel.CHILD_ENV: "1"}):
            self.go(lambda *a, **k: 0)
        self.assertNotIn("run summary", self.log)
        self.assertEqual(self.rows(), [])


class StatusBlock(Repo):
    def test_done_since_the_last_run_and_every_open_item(self):
        runs = config.runs_dir(self.cfg)
        runs.mkdir(parents=True, exist_ok=True)
        (runs / config.RUNS_LOG).write_text('{"ts": 100, "end": 200, "exit": 0}\n')
        for n, st in ((3, {"status": "done", "touched": 50}), (4, {"status": "done", "touched": 150}),
                      (5, {"status": "failed", "failure": {"reason": "x"}, "touched": 10})):
            write_json(runs / str(n) / "state.json", {"number": n, "key": f"#{n}", **st})
        text = self.loop().status_block()
        self.assertIn("Done: #4 merged", text)
        self.cfg["loop"] = {**self.cfg["loop"], "scope": "#5"}
        self.assertNotIn("#4", self.loop().status_block())
        self.assertNotIn("#3", text)
        self.assertIn("Needs you: #5 failed: x", text)


ISSUE = "https://github.com/o/r/issues/7"


class UrlTracker(Tracker):
    """Comments return the URL gh prints; the issue carries its url."""

    def __init__(self):
        super().__init__()
        self.issue["url"] = ISSUE
        self.n = 0

    def issue_comment(self, n, body):
        super().issue_comment(n, body)
        self.n += 1
        return f"{ISSUE}#issuecomment-{self.n}"

    def comment(self, pr, body):
        self._do("comment", pr, body)
        return f"{pr}#issuecomment-99"

    def issue_comments(self, n):
        return []

    live = None  # the PR body on GitHub (None: as last sent, pr.md)

    def edit_pr_body(self, ref, bf):
        self._do("edit_pr_body", ref, Path(bf).read_text())

    def pr_body(self, ref):
        self._do("pr_body", ref)
        return self.live


class Links(Repo):
    def setUp(self):
        super().setUp()
        self.tr = UrlTracker()

    def test_failed_run_keeps_the_issue_url_and_the_comment_url(self):
        ok, run = self.run_ticket()
        self.assertEqual(run["url"], ISSUE)
        self.assertEqual(run["failure_reported"]["url"], f"{ISSUE}#issuecomment-1")
        self.assertEqual(summary.entry(run.s)["link"], f"{ISSUE}#issuecomment-1")

    def test_questions_keep_their_comment_url(self):
        self.cfg["loop"]["questions"] = {**self.cfg["loop"]["questions"], "enabled": True}
        lp, run = self.loop(), Run(self.cfg, 7)
        with redirect_stderr(io.StringIO()):
            lp._ask(run, {**self.tr.issue, "key": "#7"}, {"questions": [{"question": "a?", "options": ["x", "y"]}]})
        self.assertEqual(run["questions"][-1]["url"], f"{ISSUE}#issuecomment-1")

    def test_needs_human_keeps_the_pr_comment_url(self):
        lp, run = self.loop(), Run(self.cfg, 7)
        run.set(key="#7", pr="https://github.com/o/r/pull/5", status="pr_open")
        with redirect_stderr(io.StringIO()):
            lp._needs_human(run, "fix-comments:1 changed nothing")
        self.assertEqual(run["needs_human"]["url"], "https://github.com/o/r/pull/5#issuecomment-99")

    def test_a_cap_in_refine_needs_you_with_its_comment(self):
        from agentkit import spend
        lp, run = self.loop(), Run(self.cfg, 7)
        run.set(key="#7", refine={"ok": False, "reasons": ["no criteria"]})
        e = spend.CapReached({"cap": "ticket_max", "spent": 1.0, "max": 1.0})
        with redirect_stderr(io.StringIO()):
            lp._capped_in_refine(run, {**self.tr.issue, "key": "#7"}, "#7", e)
        x = summary.entry(Run(self.cfg, 7).s)
        self.assertEqual((x["bucket"], x["link"]), ("needs_you", f"{ISSUE}#issuecomment-1"))
        self.assertIn("## Status", self.tr.comment_of())

    def test_refine_proposal_keeps_its_comment_url(self):
        def claude(text, *, step, **kw):
            return {"criteria": ["a"], "split": [], "questions": []}, "sid"
        lp, run = self.loop(), Run(self.cfg, 7)
        lp.claude = claude
        self.tr.issue["labels"] = ["ready-for-agent"]
        row = {"body_hash": "h", "proposed": False}
        with redirect_stderr(io.StringIO()):
            lp._propose(run, {**self.tr.issue, "key": "#7"}, "#7", {"reasons": ["no criteria"], "criteria": []}, row)
        self.assertEqual(run["refine"]["url"], f"{ISSUE}#issuecomment-1")


PR = "https://github.com/o/r/pull/5"
BODY = "Closes #7\n\n## Status\n\n- Done: x\n- Not verified: nothing\n- Needs you: review and merge\n\n## Summary\n\ns\n"


class StatusKeptCurrent(Repo):
    def setUp(self):
        super().setUp()
        self.tr = UrlTracker()
        self.lp, self.run = self.loop(), Run(self.cfg, 7)
        self.run.set(key="#7", pr=PR, status="pr_open", gates={"ok": True, "results": [{"name": "check", "ok": True}]})
        (self.run.dir / "pr.md").write_text(BODY)
        self.tr.live = BODY

    def edits(self):
        return [c[2] for c in self.tr.calls if c[0] == "edit_pr_body"]

    def test_needs_human_rewrites_the_status_and_its_comment_has_the_block(self):
        with redirect_stderr(io.StringIO()):
            self.lp._needs_human(self.run, "fix-comments:1 changed nothing")
        comment = next(c[2] for c in self.tr.calls if c[0] == "comment")
        self.assertIn("## Status\n\n- Done: gates green (check)", comment)
        self.assertIn(f"- Needs you: fix-comments:1 changed nothing ({PR})", comment)
        body = self.edits()[-1]
        self.assertIn("- Needs you: fix-comments:1 changed nothing (https://github.com/o/r/pull/5#issuecomment-99)\n", body)
        self.assertTrue(body.startswith("Closes #7\n\n## Status\n\n- Done: gates green (check)"))
        self.assertTrue(body.endswith("\n\n## Summary\n\ns\n"))
        self.assertEqual((self.run.dir / "pr.md").read_text(), body)

    def test_edits_made_on_github_are_kept(self):
        self.tr.live = BODY.replace("## Summary\n\ns\n", "## Summary\n\ns, edited by a human\n")
        with redirect_stderr(io.StringIO()):
            self.lp._refresh_status(self.run)
        self.assertTrue(self.edits()[-1].endswith("s, edited by a human\n"))
        self.assertIn("- Done: gates green (check)", self.edits()[-1])

    def test_unchanged_status_is_not_edited_again(self):
        with redirect_stderr(io.StringIO()):
            self.lp._refresh_status(self.run)
            self.lp._refresh_status(self.run)
        self.assertEqual(len(self.edits()), 1)

    def test_no_pr_body_on_disk_no_edit(self):
        (self.run.dir / "pr.md").unlink()
        with redirect_stderr(io.StringIO()):
            self.lp._refresh_status(self.run)
        self.assertEqual(self.edits(), [])

    def test_override_clears_the_failure_and_updates_the_status(self):
        self.run.set(status="needs_human", failure={"reason": "gates still failing"})
        self.lp._address_safely = lambda r: True
        with redirect_stderr(io.StringIO()):
            self.lp.address_now(7)
        self.assertIsNone(Run(self.cfg, 7)["failure"])
        self.assertIn("- Needs you: review and merge", self.edits()[-1])

    def test_a_tracker_error_is_logged_not_raised(self):
        self.tr.broken.add("edit_pr_body")
        with redirect_stderr(io.StringIO()) as err:
            self.lp._refresh_status(self.run)
        self.assertIn("could not update the PR's Status", err.getvalue())
        self.assertEqual((self.run.dir / "pr.md").read_text(), BODY)


class FailureComment(Repo):
    def test_failure_comment_has_the_block(self):
        self.tr = UrlTracker()
        ok, run = self.run_ticket()
        body = self.tr.comment_of()
        self.assertIn("## Status\n\n- Done: nothing\n- Not verified: gates not run;", body)
        self.assertIn(f"- Needs you: failed: implementer produced no changes ({ISSUE})", body)


class ReportAndDoctor(Repo):
    def put(self, n, **st):
        write_json(config.runs_dir(self.cfg) / str(n) / "state.json", {"number": n, "key": f"#{n}", **st})

    def test_report_json_summary_in_the_since_window(self):
        self.put(3, status="done", touched=50)
        self.put(4, status="questions", questions=[{"items": ["a?"]}], touched=150)
        from agentkit import cli
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)
        (self.repo / ".agent").mkdir(exist_ok=True)
        (self.repo / ".agent" / "config.json").write_text('{"gates": []}')
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out, redirect_stderr(io.StringIO()):
            cli.main(["report", "--json", "--since", "100"])
        s = json.loads(out.getvalue())["summary"]
        self.assertEqual((s["done"], [x["action"] for x in s["needs_you"]]), ([], ["answer 1 question"]))

    def test_report_html_writes_the_page_to_out(self):
        self.put(3, status="done", title="<b>x</b>", touched=50)
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)
        (self.repo / ".agent").mkdir(exist_ok=True)
        (self.repo / ".agent" / "config.json").write_text('{"gates": []}')
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["report", "--html"]), 0)
            self.assertEqual(cli.main(["report", "--html", "--out", "x/r.html"]), 0)
        default = config.runs_dir(self.cfg) / "report.html"
        self.assertIn(str(default), out.getvalue())
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", (self.repo / "x" / "r.html").read_text())
        self.assertTrue(default.exists())
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["report", "--html", "--json"])

    def check(self, now=10_000):
        return doctor.check_needs_you(doctor.Ctx(self.cfg, None, None, None, now=now))[0]

    def test_doctor_ok_when_nothing_needs_you(self):
        self.put(3, status="done", touched=50)
        self.assertEqual((self.check()["ok"], self.check()["warn"]), (True, False))

    def test_doctor_warns_with_the_actions_and_the_oldest_age(self):
        self.put(4, status="questions", questions=[{"items": ["a?", "b?"]}], touched=10_000 - 3 * 86400)
        self.put(5, status="failed", failure={"reason": "boom"}, touched=10_000 - 3600)
        r = self.check()
        self.assertTrue(r["warn"])
        self.assertEqual(r["hint"], "2 tickets need you (oldest 3d ago): #4 answer 2 questions, #5 failed: boom; "
                                    "`agent-kit status` has the links")


class SinceLast(unittest.TestCase):
    def test_old_done_drops_old_open_stays(self):
        b = summary.for_status([{"number": 1, "status": "done", "touched": 5},
                                {"number": 2, "status": "stale", "touched": 5},
                                {"number": 3, "refine": {"ok": False, "reasons": ["x"]}, "touched": 5},
                                {"number": 4, "refine": {"ok": False, "reasons": ["x"]}, "touched": 15}], 10)
        self.assertEqual((b["done"], [x["number"] for x in b["not_done"]]), ([], [2, 4]))


if __name__ == "__main__":
    unittest.main()
