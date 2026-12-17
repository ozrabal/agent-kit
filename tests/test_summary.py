"""The Done / Not done / Needs you block (summary.py) on fixture states. Run: python3 -m unittest tests.test_summary"""
import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import summary  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402
from agentkit.loop import Loop  # noqa: E402
from fake_tracker import FakeTrackerBase  # noqa: E402

LABELS = DEFAULTS["tracker"]["labels"]
REPO = "https://github.com/o/r"
GREEN = {"ok": True, "results": [{"name": "test", "ok": True}, {"name": "lint", "ok": True}]}


def st(n, status, **kv):
    return {"number": n, "key": f"#{n}", "title": f"t{n}", "status": status, "url": f"{REPO}/issues/{n}", **kv}


class Entry(unittest.TestCase):
    def e(self, state):
        return summary.entry(state)

    def test_green_open_pr_is_done(self):
        x = self.e(st(12, "pr_open", pr=f"{REPO}/pull/50", gates=GREEN, reviews=[{"pass": True, "findings": []}]))
        self.assertEqual((x["bucket"], x["text"]), ("done", "#12 PR #50 (gates green, review passed)"))
        self.assertEqual(x["pr"], f"{REPO}/pull/50")

    def test_skipped_review_and_no_gates_are_said(self):
        x = self.e(st(12, "pr_open", pr=f"{REPO}/pull/50", reviews=[{"skipped": "docs only", "pass": True}]))
        self.assertEqual(x["text"], "#12 PR #50 (no gates, review skipped)")

    def test_merged_is_done(self):
        x = self.e(st(14, "done", pr=f"{REPO}/pull/51", merged=1))
        self.assertEqual((x["bucket"], x["text"]), ("done", "#14 merged"))

    def test_stale_is_not_done_with_the_evidence(self):
        x = self.e(st(15, "stale", stale=[{"action": "stale", "point": "pick", "evidence": "src/x.py removed"}]))
        self.assertEqual((x["bucket"], x["text"]), ("not_done", "#15 (stale: src/x.py removed)"))

    def test_waiting_on_an_overlapping_pr_is_not_done(self):
        x = self.e(st(17, None, stale=[{"action": "waits", "point": "pick", "evidence": "PR #9 touches a.py"}]))
        self.assertEqual((x["bucket"], x["text"]), ("not_done", "#17 (waits: PR #9 touches a.py)"))

    def test_questions_need_you_with_the_comment_link(self):
        q = [{"round": 1, "items": ["a?", "b?"], "answers": None, "url": f"{REPO}/issues/13#issuecomment-1"}]
        x = self.e(st(13, "questions", questions=q))
        self.assertEqual((x["bucket"], x["action"], x["link"]),
                         ("needs_you", "answer 2 questions", f"{REPO}/issues/13#issuecomment-1"))
        self.assertEqual(x["text"], f"#13 answer 2 questions ({REPO}/issues/13#issuecomment-1)")

    def test_ci_limit_needs_you_with_the_checks_link(self):
        x = self.e(st(16, "needs_human", pr=f"{REPO}/pull/52", ci_rounds=2,
                      needs_human={"reason": "CI failed on abc1234 (test); CI rounds used: 2 of 2"}))
        self.assertEqual((x["bucket"], x["action"], x["link"]), ("needs_you", "CI failed 2x", f"{REPO}/pull/52/checks"))

    def test_other_needs_human_links_its_comment_else_the_pr(self):
        x = self.e(st(18, "needs_human", pr=f"{REPO}/pull/53", needs_human={"reason": "fix-comments:1 changed nothing"}))
        self.assertEqual((x["action"], x["link"]), ("fix-comments:1 changed nothing", f"{REPO}/pull/53"))
        x = self.e(st(18, "needs_human", pr=f"{REPO}/pull/53",
                      needs_human={"reason": "x", "url": f"{REPO}/pull/53#issuecomment-7"}))
        self.assertEqual(x["link"], f"{REPO}/pull/53#issuecomment-7")

    def test_draft_pr_of_a_failure_needs_you(self):
        x = self.e(st(19, "needs_human", pr=f"{REPO}/pull/54", failure={"reason": "gates still failing"}))
        self.assertEqual((x["bucket"], x["action"], x["link"]), ("needs_you", "gates still failing", f"{REPO}/pull/54"))

    def test_failed_run_needs_you_with_the_issue_comment(self):
        x = self.e(st(20, "failed", failure={"reason": "implementer produced no changes"},
                      failure_reported={"ts": 1, "url": f"{REPO}/issues/20#issuecomment-3"}))
        self.assertEqual((x["bucket"], x["action"], x["link"]),
                         ("needs_you", "failed: implementer produced no changes", f"{REPO}/issues/20#issuecomment-3"))

    def test_failed_run_without_a_comment_links_the_issue(self):
        x = self.e(st(20, "failed", failure={"reason": "boom"}))
        self.assertEqual(x["link"], f"{REPO}/issues/20")

    def test_refine_proposal_waiting_needs_your_approval(self):
        x = self.e(st(21, None, refine={"ok": False, "proposed": True, "url": f"{REPO}/issues/21#issuecomment-4"}))
        self.assertEqual((x["bucket"], x["action"], x["link"]),
                         ("needs_you", "review the refine proposal (`agent-kit refine --apply 21`)",
                          f"{REPO}/issues/21#issuecomment-4"))

    def test_refine_not_ready_without_a_proposal_is_not_done(self):
        x = self.e(st(22, None, refine={"ok": False, "reasons": ["no acceptance criteria"]}))
        self.assertEqual((x["bucket"], x["text"]), ("not_done", "#22 (not ready: no acceptance criteria)"))

    def test_interrupted_and_abandoned_are_not_done(self):
        self.assertEqual(self.e(st(23, "implementing"))["text"], "#23 (not finished: implementing)")
        self.assertEqual(self.e(st(23, "fixing-review-2"))["text"], "#23 (not finished: fixing-review-2)")
        x = self.e(st(24, "abandoned", abandoned={"ts": 1, "pr": f"{REPO}/pull/9"}))
        self.assertEqual((x["bucket"], x["text"]), ("not_done", "#24 (abandoned: PR #9 closed without merge)"))

    def test_link_falls_back_to_the_issue_from_the_pr_url(self):
        s = st(25, "questions", questions=[{"round": 1, "items": ["a?"]}], pr=f"{REPO}/pull/60")
        del s["url"]
        self.assertEqual(self.e(s)["link"], f"{REPO}/issues/25")

    def test_a_fix_on_the_open_pr_is_still_done(self):
        x = self.e(st(12, "fixing-review-ci", pr=f"{REPO}/pull/50", gates=GREEN))
        self.assertEqual((x["bucket"], x["text"]), ("done", "#12 PR #50 (gates green, no review, fixing ci)"))

    def test_touched_but_never_started_appears(self):
        self.assertEqual(self.e(st(30, None, refine={"ok": True}))["text"], "#30 (not started)")
        self.assertEqual(self.e(st(31, None, scope="#31"))["text"], "#31 (not started)")
        x = self.e(st(32, None, parallel={"batch": [32], "error": "worktree add failed"}))
        self.assertEqual(x["text"], "#32 (setup failed: worktree add failed)")

    def test_refine_stopped_by_a_cap_needs_you(self):
        x = self.e(st(33, None, refine={"ok": False, "capped": "budget_usd.ticket_max $1.00 reached", "url": "C"}))
        self.assertEqual((x["bucket"], x["link"]), ("needs_you", "C"))
        self.assertIn("refine stopped by a spend cap", x["action"])

    def test_entry_carries_touched(self):
        self.assertEqual(self.e(st(12, "done", touched=7))["touched"], 7)

    def test_a_ticket_key_is_used(self):
        x = self.e({**st(12, "done"), "key": "ABC-1"})
        self.assertEqual(x["text"], "ABC-1 merged")


class Build(unittest.TestCase):
    def test_every_ticket_once_in_number_order(self):
        states = [st(14, "done"), st(12, "pr_open", pr=f"{REPO}/pull/50", gates=GREEN),
                  st(15, "stale", stale=[{"action": "stale", "point": "pick", "evidence": "gone"}])]
        b = summary.build(states)
        self.assertEqual([x["number"] for x in b["done"]], [12, 14])
        self.assertEqual([x["number"] for x in b["not_done"]], [15])
        self.assertEqual(b["needs_you"], [])

    def test_a_run_with_no_record_is_left_out(self):
        self.assertEqual(summary.build([{"number": 3}]), {"done": [], "not_done": [], "needs_you": []})


class Render(unittest.TestCase):
    def test_three_lines_like_the_issue(self):
        q = [{"round": 1, "items": ["a?", "b?"], "url": "L1"}]
        b = summary.build([st(12, "pr_open", pr=f"{REPO}/pull/50", gates=GREEN, reviews=[{"pass": True}]),
                           st(14, "done"), st(15, "stale", stale=[{"action": "stale", "point": "pick",
                                                                   "evidence": "src/x.py removed"}]),
                           st(13, "questions", questions=q)])
        self.assertEqual(summary.render(b), "Done: #12 PR #50 (gates green, review passed), #14 merged\n"
                                            "Not done: #15 (stale: src/x.py removed)\n"
                                            "Needs you: #13 answer 2 questions (L1)")

    def test_empty_buckets_are_left_out_and_nothing_says_so(self):
        self.assertEqual(summary.render(summary.build([st(14, "done")])), "Done: #14 merged")
        self.assertEqual(summary.render(summary.build([])), "no tickets touched")


class Touched(unittest.TestCase):
    def test_touched_at_or_after_since(self):
        self.assertTrue(summary.touched_since({"touched": 10}, 10))
        self.assertFalse(summary.touched_since({"touched": 9}, 10))
        self.assertFalse(summary.touched_since({}, 10))
        self.assertTrue(summary.touched_since({}, None))


RED = {"status": "red", "reason": "red on base -> green on branch", "files": ["tests/a.py"], "gate": "test"}
PASSED = {"pass": True, "findings": [], "criteria": [{"criterion": "a", "met": True}]}


class FakeRun:
    """What _pr_body reads of a Run: run[k] and run.s."""

    def __init__(self, **s):
        self.s = s

    def __getitem__(self, k):
        return self.s.get(k)


def cfg(policy="manual"):
    c = copy.deepcopy(DEFAULTS)
    c["merge"]["policy"] = policy
    return c


class TicketMd(unittest.TestCase):
    def md(self, state, c=None):
        return summary.ticket_md(state, c or cfg())

    def test_verified_pr_says_what_was_checked_and_asks_for_the_merge(self):
        md = self.md(st(12, "pr_open", pr=f"{REPO}/pull/50", gates=GREEN, reviews=[PASSED], tdd=RED))
        self.assertEqual(md, "## Status\n\n"
                             "- Done: gates green (test, lint); review passed (1 round); tests red on base -> green\n"
                             "- Not verified: nothing\n"
                             "- Needs you: review and merge\n")

    def test_unproven_findings_are_not_verified_apart_from_minor_ones(self):
        rv = {**PASSED, "findings": [{"severity": "minor", "file": "a.py", "issue": "x"},
                                     {"severity": "minor", "file": "b.py", "issue": "y", "unproven": "major"}]}
        md = self.md(st(12, "pr_open", gates=GREEN, reviews=[rv], tdd=RED))
        self.assertIn("- Not verified: 1 minor finding left; 1 unproven finding (no file:line or evidence)\n", md)

    def test_disputed_findings_are_not_verified(self):
        refuted = {"verdict": "REFUTED", "reason": "doesnt_exist", "note": "n"}
        rv = {**PASSED, "findings": [{"severity": "major", "file": "a.py", "issue": "x", "verify": refuted}]}
        md = self.md(st(12, "pr_open", gates=GREEN, reviews=[rv], tdd=RED))
        self.assertIn("- Not verified: 1 disputed finding (refuted by the verifier: check it)\n", md)

    def test_auto_merge_needs_nothing(self):
        md = self.md(st(12, "pr_open", gates=GREEN, reviews=[PASSED], tdd=RED), cfg("auto"))
        self.assertIn("- Needs you: nothing (merge.policy auto merges it when CI is green)\n", md)

    def test_not_verified_lists_every_gap(self):
        rv = {"pass": True, "findings": [{"severity": "minor", "file": "a.py", "issue": "x"},
                                          {"severity": "nit", "file": "b.py", "issue": "y"}],
              "criteria": [{"criterion": "a", "met": True}, {"criterion": "b", "met": False}]}
        md = self.md(st(12, "pr_open", reviews=[rv], tdd={"status": "no_tests", "reason": "no test files added or changed"}))
        self.assertIn("- Done: review passed (1 round)\n", md)
        self.assertIn("- Not verified: no gates configured; tests: no test files added or changed; "
                      "1 acceptance criterion unmet; 2 minor findings left\n", md)

    def test_skipped_review_and_tdd_off(self):
        md = self.md(st(12, "pr_open", gates=GREEN, reviews=[{"skipped": "docs only", "pass": True}]))
        self.assertIn("- Done: gates green (test, lint)\n", md)
        self.assertIn("- Not verified: review skipped (docs only); tests: red/green check off (loop.tdd)\n", md)

    def test_gates_and_tdd_configured_but_not_run(self):
        c = cfg()
        c["gates"] = [{"name": "test", "cmd": "x"}]
        c["loop"]["tdd"] = {**c["loop"]["tdd"], "enabled": True}
        md = self.md(st(12, "failed", failure={"reason": "boom"}), c)
        self.assertIn("- Not verified: gates not run; no automated review; tests: red/green check not run\n", md)

    def test_protected_review_not_run(self):
        md = self.md(st(12, "needs_human", gates=GREEN, reviews=[{"protected": True, "pass": False}],
                        failure={"reason": "changes protected files"}))
        self.assertIn("review not run (protected files changed)", md)

    def test_failure_needs_you_with_the_reason(self):
        md = self.md(st(19, "needs_human", pr=f"{REPO}/pull/54", gates={"ok": False, "results": [{"name": "test", "ok": False}]},
                        failure={"reason": "gates still failing"}))
        self.assertIn("- Done: nothing\n", md)
        self.assertIn("- Not verified: gates failing (test)", md)
        self.assertIn(f"- Needs you: gates still failing ({REPO}/pull/54)\n", md)


class WithStatus(unittest.TestCase):
    MD = "## Status\n\n- Done: new\n"

    def test_replaces_the_section_up_to_the_next_heading(self):
        body = "Closes #7\n\n## Status\n\n- Done: old\n\n## Summary\n\ns\n"
        self.assertEqual(summary.with_status(body, self.MD), "Closes #7\n\n## Status\n\n- Done: new\n\n## Summary\n\ns\n")

    def test_last_section(self):
        self.assertEqual(summary.with_status("Closes #7\n\n## Status\n\nold\n", self.MD),
                         "Closes #7\n\n## Status\n\n- Done: new\n")

    def test_an_older_body_gets_it_after_closes(self):
        self.assertEqual(summary.with_status("Closes #7\n\n## Summary\n\ns\n", self.MD),
                         "Closes #7\n\n## Status\n\n- Done: new\n\n## Summary\n\ns\n")


class PrBody(unittest.TestCase):
    def body(self, failure=None):
        lp = Loop.__new__(Loop)  # _pr_body needs only cfg
        lp.tr = FakeTrackerBase()
        lp.cfg = cfg()
        return lp._pr_body({"number": 7, "key": "#7", "title": "t"}, {"summary": "s"},
                           FakeRun(gates=GREEN, reviews=[PASSED], tdd=RED), failure)

    def test_status_comes_right_after_closes(self):
        self.assertTrue(self.body().startswith("Closes #7\n\n## Status\n\n- Done: gates green"))

    def test_a_failed_draft_says_what_needs_you(self):
        self.assertIn("- Needs you: gates still failing\n", self.body({"reason": "gates still failing", "details": ""}))


if __name__ == "__main__":
    unittest.main()
