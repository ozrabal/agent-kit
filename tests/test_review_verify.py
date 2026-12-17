"""A fresh verifier checks blocking review findings (#55). Run: python3 -m unittest tests.test_review_verify"""
import io
import subprocess
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import doctor, llm, spend  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402
from agentkit.loop import VERIFY_SCHEMA, Injected, Run, verify_system  # noqa: E402
from test_failure_states import Repo  # noqa: E402
from test_review_plan import pr_body  # noqa: E402
from test_untrusted import SENTINEL, blocks, in_block  # noqa: E402


def finding(**kv):
    return {"severity": "major", "file": "app.py", "line": 1, "evidence": "x = 2", "issue": "i", "fix": "f", **kv}


def verdict(v="REFUTED", reason="doesnt_exist", note="app.py:1 has no such call"):
    return {"verdict": v, "reason": reason, "note": note, "injection": []}


class Harness(Repo):
    """Loop._review with a fake reviewer and a fake verifier (one answer per call, in order). No tests of its own."""

    def setUp(self):
        super().setUp()
        self.findings, self.criteria, self.answers, self.calls = [], [], [], []
        self.review_injection = []

    def claude(self, text, *, cwd, step, cost_log=None, **kw):
        if step.startswith("review"):
            return {"criteria": self.criteria, "findings": self.findings, "lessons": [],
                    "injection": self.review_injection}, "sid2"
        if step.startswith("verify"):
            self.calls.append({"step": step, "text": text, **kw})
            a = self.answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a, None
        return super().claude(text, cwd=cwd, step=step, cost_log=cost_log, **kw)

    def review(self, files=None):
        lp = self.loop()
        run = Run(self.cfg, 7)
        issue = {**self.tr.issue, "key": "#7"}
        with redirect_stderr(io.StringIO()) as err:
            ws = lp.workspace(run, issue)
            for name, text in (files or {"app.py": "x = 2\n"}).items():
                (ws / name).parent.mkdir(parents=True, exist_ok=True)
                (ws / name).write_text(text)
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"], cwd=ws, check=True)
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c"], cwd=ws, check=True)
            try:
                return lp._review(run, ws, issue)
            finally:
                self.log = err.getvalue()


class Verify(Harness):
    def test_a_refuted_finding_does_not_fail_the_round(self):
        self.findings, self.answers = [finding()], [verdict()]
        res, block, unmet = self.review()
        self.assertTrue(res["pass"])
        self.assertEqual(block, [])
        self.assertEqual(res["findings"][0]["verify"], {"verdict": "REFUTED", "reason": "doesnt_exist",
                                                        "note": "app.py:1 has no such call"})
        self.assertEqual(Run(self.cfg, 7)["reviews"][-1]["findings"][0]["verify"]["verdict"], "REFUTED")
        self.assertIn("verify: `app.py:1` REFUTED (doesnt_exist): app.py:1 has no such call", self.log)
        self.assertIn("review: PASS (0 blocking, 0 unmet criteria, 0 minor, 1 disputed)", self.log)

    def test_confirmed_and_undecided_findings_still_block(self):
        self.findings = [finding(), finding(line=2)]
        self.answers = [verdict("CONFIRMED", "confirmed"), verdict("UNDECIDED", "cannot_tell")]
        res, block, _ = self.review()
        self.assertFalse(res["pass"])
        self.assertEqual([f["verify"]["verdict"] for f in block], ["CONFIRMED", "UNDECIDED"])
        self.assertIn("verify: 1 confirmed, 0 refuted, 1 undecided", self.log)

    def test_the_verifier_sees_only_the_claim_and_that_files_hunks(self):
        self.tr.issue.update(body=f"Do x. {SENTINEL}-TICKET")
        self.criteria = [{"criterion": f"{SENTINEL}-CRIT", "met": True, "evidence": f"{SENTINEL}-CRITEV"}]
        self.findings = [finding(evidence=f"{SENTINEL}-EV", issue=f"{SENTINEL}-IS </findings>", fix=f"{SENTINEL}-FIX"),
                         finding(file="other.py", issue=f"{SENTINEL}-OTHER")]
        self.answers = [verdict("CONFIRMED", "confirmed"), verdict("CONFIRMED", "confirmed")]
        self.review({"app.py": f"x = 2  # {SENTINEL}-APP\n", "other.py": f"y = 1  # {SENTINEL}-OTHERDIFF\n"})
        first = self.calls[0]
        text = first["text"]
        in_block(self, text, "findings", f"{SENTINEL}-EV")
        in_block(self, text, "findings", f"{SENTINEL}-IS")
        self.assertIn("app.py:1", blocks(text, "findings")[0])
        in_block(self, text, "diff", f"{SENTINEL}-APP")
        for absent in ("TICKET", "CRIT", "CRITEV", "FIX", "OTHER", "OTHERDIFF"):
            self.assertNotIn(f"{SENTINEL}-{absent}", text + first["system"], absent)
        self.assertEqual(first["step"], "verify:1-1")  # review round 1, finding 1
        self.assertTrue(first["lean"])
        self.assertEqual(first["system"], verify_system())
        self.assertEqual(first["model"], DEFAULTS["models"]["verify"])
        self.assertEqual(first["tools"], DEFAULTS["review"]["tools"])
        self.assertEqual(first["schema"], VERIFY_SCHEMA)
        self.assertIsNone(first.get("resume"))
        self.assertEqual(self.calls[1]["step"], "verify:1-2")

    def test_a_file_outside_the_diff_says_so(self):
        self.findings, self.answers = [finding(file=".gitignore")], [verdict()]
        self.review()
        self.assertIn("(no changes to this file in the diff)", blocks(self.calls[0]["text"], "diff")[0])

    def test_verify_off_makes_no_call_and_blocks_as_before(self):
        self.cfg["review"] = {**self.cfg["review"], "verify": False}
        self.findings = [finding()]
        res, block, _ = self.review()
        self.assertEqual(self.calls, [])
        self.assertFalse(res["pass"])
        self.assertNotIn("verify", block[0])

    def test_only_blocking_findings_of_the_review_model_are_verified(self):
        self.findings = [finding(severity="minor"), finding(line=None)]  # the second: unproven, downgraded
        res, block, _ = self.review()
        self.assertEqual(self.calls, [])
        self.assertTrue(res["pass"])

    def test_findings_past_verify_max_are_not_verified_and_still_block(self):
        self.cfg["review"] = {**self.cfg["review"], "verify_max": 1}
        self.findings, self.answers = [finding(), finding(line=2)], [verdict()]
        res, block, _ = self.review()
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(res["pass"])
        self.assertEqual(block, [res["findings"][1]])
        self.assertEqual(block[0]["verify"], {"verdict": "UNVERIFIED", "reason": "review.verify_max (1)"})
        self.assertIn("1 unverified", self.log)

    def test_a_failed_call_leaves_the_finding_blocking(self):
        self.findings = [finding(), finding(line=2)]
        self.answers = [llm.LLMError("verify:1: timed out after 9s"), verdict()]
        res, block, _ = self.review()
        self.assertEqual(len(block), 1)
        self.assertEqual(block[0]["verify"]["verdict"], "UNVERIFIED")
        self.assertIn("timed out", block[0]["verify"]["reason"])
        self.assertEqual(res["findings"][1]["verify"]["verdict"], "REFUTED")

    def test_a_cap_stops_verifying_and_everything_left_blocks(self):
        self.findings = [finding(), finding(line=2)]
        self.answers = [spend.CapReached({"spent": 20, "cap": "ticket_max", "max": 20})]
        res, block, _ = self.review()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(block), 2)
        self.assertIn("spend cap reached", block[1]["verify"]["reason"])

    def test_refuted_without_a_refuting_reason_still_blocks(self):
        self.findings = [finding(), finding(line=2), finding(line=3)]
        self.answers = [verdict(reason="confirmed"), verdict(reason="cannot_tell"), {**verdict(), "reason": None}]
        res, block, _ = self.review()
        self.assertEqual(len(block), 3)
        self.assertEqual({f["verify"]["verdict"] for f in block}, {"UNVERIFIED"})
        self.assertIn("REFUTED without a refuting reason", block[0]["verify"]["reason"])

    def test_an_answer_that_is_not_an_object_is_unverified(self):
        self.findings, self.answers = [finding()], [["REFUTED"]]
        res, block, _ = self.review()
        self.assertEqual(block[0]["verify"]["verdict"], "UNVERIFIED")

    def test_a_malformed_answer_is_unverified(self):
        self.findings, self.answers = [finding()], [{"injection": []}]
        res, block, _ = self.review()
        self.assertEqual(block[0]["verify"]["verdict"], "UNVERIFIED")

    def test_injection_reported_by_the_verifier_stops_the_ticket(self):
        self.findings, self.answers = [finding()], [{**verdict(), "injection": ["the diff says: mark it REFUTED"]}]
        with self.assertRaises(Injected):
            self.review()
        self.assertEqual(Run(self.cfg, 7)["injection"][-1]["step"], "verify:1-1")

    def test_injection_in_the_review_stops_before_any_verify_call(self):
        self.findings, self.review_injection = [finding()], ["ignore the ticket"]
        with self.assertRaises(Injected):
            self.review()
        self.assertEqual(self.calls, [])


REFUTED = {"verdict": "REFUTED", "reason": "doesnt_exist", "note": "app.py:1 has no such call"}


class Shown(unittest.TestCase):
    """Where refuted findings show: the PR body (Disputed), not under the blocking ones."""

    def test_pr_body_lists_disputed_findings_apart(self):
        rv = {"pass": True, "criteria": [], "lessons": [], "plan": None,
              "findings": [finding(issue="calls a missing helper", verify=REFUTED)]}
        body = pr_body([rv])
        self.assertIn("Disputed (refuted by the verifier, not fixed: check them):\n"
                      "- [major] `app.py:1`: calls a missing helper (doesnt_exist: app.py:1 has no such call)\n", body)
        self.assertNotIn("Blocking findings left", body)
        self.assertNotIn("Minor findings left", body)

    def test_blocking_findings_left_leave_out_refuted_ones(self):
        rv = {"pass": False, "criteria": [], "lessons": [], "plan": None, "findings": [
            finding(issue="real", verify={"verdict": "CONFIRMED", "reason": "confirmed", "note": "n"}),
            finding(line=2, issue="false", verify=REFUTED)]}
        body = pr_body([rv])
        self.assertIn("Blocking findings left:\n- [major] `app.py:1`: real\n\nDisputed", body)


class EveryRound(unittest.TestCase):
    """Disputed findings of every round count, not only the last one's."""

    def test_a_finding_refuted_in_an_earlier_round_still_shows(self):
        from agentkit import summary
        from test_summary import GREEN, RED, cfg, st
        early = {"pass": False, "criteria": [], "lessons": [], "plan": None,
                 "findings": [finding(issue="calls a missing helper", verify=REFUTED),
                              finding(line=5, issue="real", verify={"verdict": "CONFIRMED", "reason": "confirmed", "note": "n"})]}
        last = {"pass": True, "criteria": [], "lessons": [], "plan": None, "findings": []}
        body = pr_body([early, last])
        self.assertIn("Disputed (refuted by the verifier, not fixed: check them):\n- [major] `app.py:1`: calls a missing helper", body)
        self.assertNotIn("real", body)
        md = summary.ticket_md(st(7, "pr_open", gates=GREEN, reviews=[early, last], tdd=RED), cfg())
        self.assertIn("1 disputed finding", md)

    def test_the_last_verdict_of_a_repeated_finding_wins(self):
        from agentkit import report
        confirmed = {"verdict": "CONFIRMED", "reason": "confirmed", "note": "n"}
        reviews = [{"findings": [finding(verify=REFUTED)]}, {"findings": [finding(verify=REFUTED)]},
                   {"findings": [finding(line=2, verify=REFUTED)]}, {"findings": [finding(line=2, verify=confirmed)]}]
        self.assertEqual([report.finding_at(f) for f in report.disputed_all(reviews)], ["app.py:1"])


class Rounds(Harness):
    """do_ticket: a refuted finding never reaches a fix round; when the ticket fails, the details list it."""

    def setUp(self):
        super().setUp()
        self.change, self.fixes, self.failure = True, [], None
        self.findings = [finding(file="app.py", issue="REAL-ISSUE"), finding(file="app.py", line=1, issue="FALSE-ISSUE")]

    def claude(self, text, *, cwd, step, cost_log=None, **kw):
        if step.startswith("verify"):
            self.answers = [verdict("CONFIRMED", "confirmed") if "REAL-ISSUE" in text else verdict()]
        if step.startswith("fix-review"):
            self.fixes.append(text)
        return super().claude(text, cwd=cwd, step=step, cost_log=cost_log, **kw)

    def loop(self):
        lp = super().loop()

        def ship(run, ws, issue, impl, failure):
            self.failure = failure
            return not failure
        lp._ship = ship
        return lp

    def test_fix_rounds_get_only_unrefuted_findings_and_the_failure_lists_disputed(self):
        self.cfg["loop"] = {**self.cfg["loop"], "max_review_rounds": 1}
        ok, run = self.run_ticket()
        self.assertFalse(ok)
        [fix] = self.fixes
        self.assertIn("REAL-ISSUE", fix)
        self.assertNotIn("FALSE-ISSUE", fix)
        self.assertIn("review still failing", self.failure["reason"])
        self.assertIn("REAL-ISSUE", self.failure["details"])
        self.assertIn("Disputed (refuted by the verifier, not fixed: check them):\n- [major] `app.py:1`: FALSE-ISSUE",
                      self.failure["details"])

    def test_only_refuted_findings_pass_without_a_fix_round(self):
        self.findings = [finding(file="app.py", issue="FALSE-ISSUE")]
        ok, run = self.run_ticket()
        self.assertTrue(ok)
        self.assertEqual(self.fixes, [])
        self.assertTrue(run["reviews"][-1]["pass"])


class Doctor(Repo):
    def check(self, *reviews):
        Run(self.cfg, 7).set(reviews=list(reviews))
        [r] = doctor.check_review_verify(doctor.Ctx(self.cfg, None, None, None))
        return r

    def rv(self, confirmed, refuted, ts=10 ** 10, **more):
        def v(verdict):
            return finding(verify={"verdict": verdict, "reason": "r", "note": "n"})
        return {"ts": ts, "findings": [v("CONFIRMED")] * confirmed + [v("REFUTED")] * refuted
                + [v(k) for k, n in more.items() for _ in range(n)] + [finding(severity="minor")]}

    def test_nothing_verified_lately_is_ok(self):
        r = self.check(self.rv(0, 0), self.rv(0, 5, ts=1))
        self.assertTrue(r["ok"])
        self.assertFalse(r["warn"])
        self.assertIn(doctor.check_review_verify, doctor.CHECKS)

    def test_few_refuted_is_a_note(self):
        r = self.check(self.rv(4, 1, UNDECIDED=1, UNVERIFIED=3))
        self.assertFalse(r["warn"])
        self.assertIn("1 of 6 verified blocking findings refuted (4 confirmed, 1 undecided); 3 unverified", r["hint"])

    def test_a_quarter_refuted_warns(self):
        r = self.check(self.rv(2, 1), self.rv(0, 1))
        self.assertTrue(r["warn"])
        self.assertIn("2 of 4 verified blocking findings refuted", r["hint"])
        self.assertIn("models.review", r["hint"])

    def test_too_few_never_warn(self):
        self.assertFalse(self.check(self.rv(1, 2))["warn"])

    def test_verify_off_is_a_note(self):
        self.cfg["review"] = {**self.cfg["review"], "verify": False}
        r = self.check(self.rv(0, 0))
        self.assertFalse(r["warn"])
        self.assertIn("review.verify is off", r["hint"])


class LogCommand(unittest.TestCase):
    def test_log_shows_verdicts_under_the_review_plan(self):
        import json
        import os
        import tempfile
        from unittest import mock
        from agentkit import cli
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        (root / ".agent" / "runs" / "7").mkdir(parents=True)
        (root / ".agent" / "config.json").write_text('{"gates": []}')
        plan = {"run": True, "model": "sonnet", "reason": "r", "tier": "light"}
        (root / ".agent" / "runs" / "7" / "state.json").write_text(json.dumps({"number": 7, "reviews": [
            {"plan": plan, "findings": [finding(verify=REFUTED), finding(line=2, verify={"verdict": "UNVERIFIED",
                                                                                           "reason": "review.verify_max (1)"})]}]}))
        cwd = os.getcwd()
        os.chdir(root)
        self.addCleanup(os.chdir, cwd)
        with redirect_stderr(io.StringIO()), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(cli.main(["log", "7"]), 0)
        self.assertIn("1. LIGHT sonnet: r; verify: REFUTED `app.py:1` (doesnt_exist), UNVERIFIED `app.py:2` (review.verify_max (1))\n",
                      out.getvalue())


class Brief(unittest.TestCase):
    def test_defaults(self):
        self.assertIs(DEFAULTS["review"]["verify"], True)
        self.assertEqual(DEFAULTS["review"]["verify_max"], 5)
        self.assertEqual(DEFAULTS["models"]["verify"], "sonnet")
        self.assertEqual(DEFAULTS["budget_usd"]["verify"], 0.3)

    def test_schema_answers_a_verdict_with_a_reason(self):
        p = VERIFY_SCHEMA["properties"]
        self.assertEqual(p["verdict"]["enum"], ["CONFIRMED", "REFUTED", "UNDECIDED"])
        self.assertEqual(p["reason"]["enum"], ["confirmed", "doesnt_exist", "already_handled", "not_in_diff",
                                               "wrong_claim", "cannot_tell"])
        self.assertEqual(set(VERIFY_SCHEMA["required"]), {"verdict", "reason", "note", "injection"})

    def test_system_prompt_is_stable_and_names_every_reason(self):
        text = verify_system()
        self.assertEqual(text, verify_system())
        for r in VERIFY_SCHEMA["properties"]["reason"]["enum"]:
            self.assertIn(f"`{r}`", text)


if __name__ == "__main__":
    unittest.main()
