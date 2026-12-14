"""Runnable acceptance checks: each ticket `Check:` must fail on the base and pass on the branch (#56).
Run: python3 -m unittest tests.test_checks"""
import copy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import checks, doctor, report, summary  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402
from agentkit.loop import Run  # noqa: E402
from test_failure_states import Repo  # noqa: E402

HAS_DONE = "grep -q DONE app.py"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class Prove(unittest.TestCase):
    """A repo whose `base` branch has app.py without DONE; each test commits a change on `work`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "base")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        self.write({"app.py": "x = 0\n"})
        git(self.repo, "switch", "-q", "-c", "work")
        self.cfg = copy.deepcopy({k: DEFAULTS[k] for k in ("loop", "workspace", "secrets")})
        self.cfg["_root"] = str(self.repo)

    def write(self, files):
        for p, text in files.items():
            (self.repo / p).write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "c")

    def prove(self, cmds, cache=None):
        return checks.prove(self.cfg, self.repo, "base", cmds, {} if cache is None else cache,
                            environ={"PATH": "/usr/bin:/bin"})

    def test_fails_on_base_and_passes_on_the_branch_is_proven(self):
        self.write({"app.py": "x = 'DONE'\n"})
        [r] = self.prove([HAS_DONE])
        self.assertEqual(r["status"], "proven")
        self.assertEqual((r["cmd"], r["base"]["code"], r["branch"]["code"]), (HAS_DONE, 1, 0))
        self.assertEqual(git(self.repo, "worktree", "list").count("\n"), 1)  # the base worktree is removed

    def test_passing_on_base_is_not_proven(self):
        self.write({"app.py": "x = 1\n"})
        [r] = self.prove(["grep -q x app.py"])
        self.assertEqual(r["status"], "passes_on_base")
        self.assertIn("passes without the change", r["reason"])
        self.assertEqual((r["base"]["code"], r["branch"]["code"]), (0, 0))  # both sides recorded

    def test_failing_on_the_branch_is_not_proven(self):
        self.write({"app.py": "x = 1\n"})
        [r] = self.prove([HAS_DONE])
        self.assertEqual(r["status"], "fails_on_branch")
        self.assertIn("exit 1 on the branch", r["reason"])

    def test_not_found_at_base_counts_as_failing_there(self):
        (self.repo / "tool.sh").write_text("#!/bin/sh\nexit 0\n")
        (self.repo / "tool.sh").chmod(0o755)
        self.write({})
        [r] = self.prove(["./tool.sh"])  # not found on base (127): the script does not exist yet
        self.assertEqual((r["status"], r["base"]["code"]), ("proven", 127))

    def test_broken_or_timed_out_on_the_branch_says_so(self):
        self.write({"app.py": "x = 1\n"})
        self.cfg["loop"]["check_timeout"] = 0.5
        broken, slow = self.prove(["no-such-tool-xyz", "sleep 5"])
        self.assertEqual(broken["status"], "fails_on_branch")
        self.assertIn("broken (exit 127", broken["reason"])
        self.assertEqual((slow["status"], slow["branch"]["code"]), ("fails_on_branch", None))
        self.assertIn("timed out", slow["reason"])

    def test_the_base_result_is_cached_per_upstream_commit(self):
        self.write({"app.py": "x = 'DONE'\n"})
        cache = {}
        self.prove([HAS_DONE], cache)
        self.assertEqual(len(cache), 1)
        cache[next(iter(cache))]["code"] = 0  # a later round: the cached base result is used, not run again
        [r] = self.prove([HAS_DONE], cache)
        self.assertEqual(r["status"], "passes_on_base")
        self.assertEqual(len(cache), 1)

    def test_setup_failing_on_base_leaves_it_unproven(self):
        self.write({"app.py": "x = 'DONE'\n"})
        self.cfg["workspace"]["setup"] = ["false"]
        [r] = self.prove([HAS_DONE])
        self.assertEqual(r["status"], "skipped")
        self.assertIn("setup failed on base", r["reason"])
        self.assertEqual(git(self.repo, "worktree", "list").count("\n"), 1)


class InTheLoop(Repo):
    """Loop._checks after gates: implement writes app.py; each fix round writes what self.fixes says."""

    def setUp(self):
        super().setUp()
        self.change, self.steps, self.fixes, self.shipped = True, [], [], []

    def claude(self, text, *, cwd, step, cost_log=None, **kw):
        self.steps.append(step)
        if step.startswith("fix") and self.fixes:
            (Path(cwd) / "app.py").write_text(self.fixes.pop(0))
        return super().claude(text, cwd=cwd, step=step, cost_log=cost_log, **kw)

    def ticket(self, body):
        self.tr.issue["body"] = body
        lp = self.loop()
        lp._ship = lambda run, ws, issue, impl, failure: self.shipped.append(failure) or not failure
        return self.run_ticket(lp)

    def test_a_check_failing_on_the_branch_starts_a_review_fix_round(self):
        self.fixes = ["x = 'DONE'\n"]
        ok, run = self.ticket(f"Do x.\n\nCheck: `{HAS_DONE}`")
        self.assertTrue(ok)
        self.assertEqual([s for s in self.steps if s.startswith("fix")], ["fix-review:1"])
        first = run["reviews"][0]["findings"][-1]
        self.assertEqual({k: first[k] for k in ("severity", "by")}, {"severity": "major", "by": "script"})
        self.assertIn(f"`{HAS_DONE}`: the check fails: exit 1 on the branch", first["issue"])
        self.assertEqual([(r["round"], r["status"]) for r in run["checks"]], [(0, "fails_on_branch"), (1, "proven")])
        self.assertTrue(all(r["ts"] for r in run["checks"]))
        self.assertIn(f"check: `{HAS_DONE}` PROVEN", self.log)

    def test_a_check_passing_on_base_fails_the_round_with_a_clear_finding(self):
        self.cfg["loop"]["triage"] = False  # triage would have called it stale before implement
        ok, run = self.ticket("Check: `grep -q x app.py`")
        self.assertFalse(ok)
        self.assertEqual(self.shipped[-1]["reason"], "review still failing after fix rounds")
        self.assertIn("`grep -q x app.py`: the check passes without the change", self.shipped[-1]["details"])

    def test_a_refused_check_stops_the_ticket_before_implement(self):
        self.cfg["loop"]["triage"] = False  # triage would have called it stale
        ok, run = self.ticket("Check: `grep -q x app.py; touch marker`")
        self.assertFalse(ok)
        self.assertEqual(self.steps, [])  # no session spent
        self.assertEqual(run["status"], "failed")
        self.assertIn("not allowed", run["failure"]["reason"])
        self.assertEqual(run["checks"][-1]["status"], "refused")
        self.assertIn("needs-human", self.tr.issue["labels"])
        self.assertFalse((Path(run["ws"]) / "marker").exists())

    def test_a_refused_check_on_resume_needs_a_human_without_fix_rounds(self):
        self.cfg["loop"]["triage"] = False
        lp = self.loop()
        lp._ship = lambda run, ws, issue, impl, failure: self.shipped.append(failure) or not failure
        run = Run(self.cfg, 7)
        issue = {**self.tr.issue, "key": "#7", "body": "Check: `grep -q x app.py; touch marker`"}
        ws = lp.workspace(run, issue)
        (ws / "app.py").write_text("x = 1\n")
        import io
        from contextlib import redirect_stderr
        with redirect_stderr(io.StringIO()):
            failure = lp._quality_rounds(run, ws, issue)
        self.assertIn("not allowed", failure["reason"])
        self.assertFalse(any(s.startswith(("fix", "review")) for s in self.steps))

    def test_pr_body_has_the_evidence_and_a_gates_line(self):
        lp = self.loop()
        run = Run(self.cfg, 7)
        run.set(checks=[PROVEN_A])
        impl = {"summary": "s", "pr_sections": [{"heading": "Evidence", "body": "ran the tests"}]}
        body = lp._pr_body({**self.tr.issue, "key": "#7"}, impl, run, None)
        ev = body[body.index("## Evidence"):]
        self.assertTrue(ev.startswith("## Evidence\n\n- Check `make a`: PROVEN: exit 1 on base"))
        self.assertIn("ran the tests", ev)
        self.assertIn("- Checks: 1 of 1 proven", body[body.index("## Gates"):])
        self.cfg["pr"]["sections"] = ["Summary"]  # no Evidence section configured: added for the checks
        body = self.loop()._pr_body({**self.tr.issue, "key": "#7"}, impl, run, None)
        self.assertIn("## Evidence\n\n- Check `make a`: PROVEN", body)

    def test_checks_off_runs_nothing_after_gates(self):
        self.cfg["loop"]["checks"] = False
        ok, run = self.ticket(f"Check: `{HAS_DONE}`")
        self.assertTrue(ok)
        self.assertIsNone(run["checks"])

    def test_dry_run_says_the_check_runs_after_gates(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            self.loop().do_ticket({"number": 7, "key": "#7", "title": "t", "body": f"Check: `{HAS_DONE}`"}, dry=True)
        self.assertIn(f"Check: `{HAS_DONE}` would run after gates (must fail on base, pass on the branch)", err.getvalue())

    def test_no_check_line_no_checks_state(self):
        ok, run = self.ticket("Do x.")
        self.assertTrue(ok)
        self.assertIsNone(run["checks"])


def row(cmd, status, rnd=0, ts=10 ** 10, base=1, branch=0, reason="r"):
    return {"ts": ts, "round": rnd, "cmd": cmd, "status": status, "reason": reason,
            "base": None if base is None else {"code": base, "secs": 0.2},
            "branch": None if branch is None else {"code": branch, "secs": 0.3}}


PROVEN_A = row("make a", "proven", reason="exit 1 on base -> passes on the branch")
FAILS_B = row("make b", "fails_on_branch", branch=2, reason="the check fails: exit 2 on the branch")


class Shown(unittest.TestCase):
    """Where results show: PR Evidence and Gates, ## Status, agent-kit log, report, doctor."""

    def test_only_the_last_round_counts(self):
        rows = [row("make a", "fails_on_branch"), FAILS_B, {**PROVEN_A, "round": 1}, {**FAILS_B, "round": 1}]
        self.assertEqual([(r["cmd"], r["round"]) for r in checks.last(rows)], [("make a", 1), ("make b", 1)])
        self.assertEqual(checks.last(None), [])

    def test_evidence_lines_name_both_sides(self):
        self.assertEqual(checks.evidence_lines([PROVEN_A, FAILS_B, row("x | y", "refused", base=None, branch=None,
                                                                        reason="it uses shell operators")]), [
            "- Check `make a`: PROVEN: exit 1 on base -> passes on the branch (base exit 1, branch exit 0, 0.5s)",
            "- Check `make b`: FAILS ON BRANCH: the check fails: exit 2 on the branch (base exit 1, branch exit 2, 0.5s)",
            "- Check `x | y`: REFUSED: it uses shell operators (not run)"])

    def test_gates_line(self):
        self.assertEqual(checks.gates_line([PROVEN_A]), "Checks: 1 of 1 proven (fail on base, pass on the branch)")
        skipped = row("make c", "skipped", base=None, branch=None, reason="setup failed on base: make (exit 2)")
        self.assertEqual(checks.gates_line([PROVEN_A, skipped]),
                         "Checks: 1 of 2 proven (1 skipped: setup failed on base: make (exit 2))")
        self.assertEqual(checks.gates_line([PROVEN_A, FAILS_B]), "Checks: FAIL: 1 of 2 proven: `make b`")
        self.assertIsNone(checks.gates_line([]))

    def test_status_done_and_not_verified(self):
        from test_summary import cfg
        CFG = cfg()
        done, gaps = summary._verified({"checks": [PROVEN_A]}, CFG)
        self.assertIn("checks proven (1 of 1)", done)
        done, gaps = summary._verified({"checks": [PROVEN_A, FAILS_B]}, CFG)
        self.assertIn("check `make b` not proven: the check fails: exit 2 on the branch", gaps)
        self.assertFalse(any("checks proven" in d for d in done))

    def test_agent_kit_log_section(self):
        lines = report.run_lines({"checks": [FAILS_B, {**PROVEN_A, "round": 1}]})
        i = lines.index("## checks")
        self.assertEqual(lines[i + 1:i + 3], ["round 0: `make b` FAILS_ON_BRANCH: the check fails: exit 2 on the branch",
                                              "round 1: `make a` PROVEN: exit 1 on base -> passes on the branch"])

    def test_report_counts_the_last_round_and_checks_are_stamped(self):
        self.assertIn("checks", report.STAMPED_LISTS)
        self.assertEqual(report.check_counts({"checks": [FAILS_B, {**PROVEN_A, "round": 1}, {**FAILS_B, "round": 1}]}),
                         {"checks": 2, "checks_failed": 1})
        self.assertEqual(report.check_counts({}), {"checks": 0, "checks_failed": 0})


class DoctorChecks(Repo):
    def check(self, rows):
        Run(self.cfg, 7).set(number=7, checks=rows)
        [r] = doctor.check_checks(doctor.Ctx(self.cfg, None, None, None))
        return r

    def test_recent_unproven_checks_warn(self):
        r = self.check([PROVEN_A, FAILS_B])
        self.assertTrue(r["warn"])
        self.assertIn("#7 `make b` fails_on_branch", r["hint"])
        self.assertIn(doctor.check_checks, doctor.CHECKS)

    def test_proven_or_old_is_fine(self):
        self.assertFalse(self.check([PROVEN_A, {**FAILS_B, "ts": 1}])["warn"])
        self.cfg["loop"]["checks"] = False
        self.assertIn("off", self.check([])["hint"])


if __name__ == "__main__":
    unittest.main()
