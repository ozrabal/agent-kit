"""Plan-first for large tickets (loop.plan_first): size, plan comment, approval, the plan stage.
Run: python3 -m unittest tests.test_plan"""
import copy
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentkit import plan, questions  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402
from agentkit.loop import Loop, Run  # noqa: E402
from test_questions import Tracker, cm, git  # noqa: E402
from test_untrusted import in_block  # noqa: E402


def lc():
    return copy.deepcopy(DEFAULTS["loop"])


def body(n_criteria=1, extra=""):
    items = "\n".join(f"- [ ] criterion {i}" for i in range(n_criteria))
    return f"Do it.\n{extra}\n## Acceptance criteria\n\n{items}\n"


class SizeTest(unittest.TestCase):
    def test_label_wins(self):
        self.assertEqual(plan.size(["size:L"], body(1), lc()), ("L", "label"))
        self.assertEqual(plan.size(["Size: s"], body(9), lc()), ("S", "label"))

    def test_size_line(self):
        self.assertEqual(plan.size([], body(1, "Size: L"), lc()), ("L", "line"))
        self.assertEqual(plan.size([], body(9, "**Size:** m"), lc()), ("M", "line"))

    def test_size_line_in_a_fence_is_ignored(self):
        self.assertEqual(plan.size([], body(1, "```\nSize: L\n```"), lc())[0], "S")

    def test_estimate_by_criteria(self):
        self.assertEqual(plan.size([], body(1), lc()), ("S", "estimate"))
        self.assertEqual(plan.size([], body(3), lc()), ("M", "estimate"))
        self.assertEqual(plan.size([], body(6), lc()), ("L", "estimate"))

    def test_estimate_by_length_and_paths(self):
        self.assertEqual(plan.size([], body(1, "x" * 4000), lc())[0], "L")
        paths = " ".join(f"`src/m{i}.py`" for i in range(8))
        self.assertEqual(plan.size([], body(1, paths), lc())[0], "L")
        self.assertEqual(plan.size([], body(1, " ".join(f"`src/m{i}.py`" for i in range(3))), lc())[0], "M")

    def test_needs_plan(self):
        c = lc()
        self.assertTrue(plan.needs(c, "L"))
        self.assertFalse(plan.needs(c, "M"))
        c["plan_first"] = []
        self.assertFalse(plan.needs(c, "L"))


class CommentTest(unittest.TestCase):
    def test_comment_has_plan_options_and_round_marker(self):
        c = plan.comment("T-1", 7, 1, "1. Edit `a.py`\n2. Test it")
        self.assertIn("1. Edit `a.py`", c)
        self.assertIn("**A)**", c)
        self.assertIn("**B)**", c)
        self.assertIn(plan.marker(7, 1), c)
        self.assertNotIn(questions.marker(7, 1), c)
        self.assertIn("implements the approved plan or plans again", c)
        self.assertNotIn(questions.NEXT, c)

    def test_answers_are_read_like_questions(self):
        c = plan.comment("T-1", 7, 2, "the plan")
        comments = [{"body": c, "association": "NONE", "author": "kit"},
                    {"body": "1A", "association": "MEMBER", "author": "bob"},
                    {"body": "1B do X", "association": "NONE", "author": "eve"}]
        self.assertEqual(plan.answers(comments, 7, 2, ("MEMBER", "OWNER"), "<!-- kit -->"), ["1A"])

    def test_plan_and_question_rounds_do_not_mix(self):
        comments = [{"body": plan.comment("T-1", 7, 1, "p"), "association": "NONE", "author": "kit"},
                    {"body": "1A", "association": "MEMBER", "author": "bob"},
                    {"body": questions.comment("T-1", 7, 1, plan.ITEMS), "association": "NONE", "author": "kit"}]
        self.assertEqual(plan.answers(comments, 7, 1, ("MEMBER",), "<!-- kit -->"), ["1A"])
        self.assertEqual(questions.answers(comments, 7, 1, ("MEMBER",), "<!-- kit -->"), [])


class VerdictTest(unittest.TestCase):
    def test_approve(self):
        self.assertEqual(plan.verdict(["1A"]), ("approve", ""))
        self.assertEqual(plan.verdict(["1: a, keep it small"]), ("approve", "keep it small"))

    def test_change(self):
        self.assertEqual(plan.verdict(["1B use a dict instead"]), ("change", "use a dict instead"))

    def test_free_text_is_a_change(self):
        self.assertEqual(plan.verdict(["Please split the parser out"]), ("change", "Please split the parser out"))

    def test_several_replies_joined(self):
        self.assertEqual(plan.verdict(["1B smaller", "also no new deps"]), ("change", "smaller\n\nalso no new deps"))


class Flow(unittest.TestCase):
    """do_ticket with an L ticket: a real worktree, a fake claude; quality rounds and ship are stubbed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        git(root, "init", "-q", "--bare", "-b", "main", "origin.git")
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        git(self.repo, "remote", "add", "origin", str(root / "origin.git"))
        (self.repo / ".gitignore").write_text(".agent/\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "seed")
        git(self.repo, "push", "-q", "origin", "main")
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg.update(_root=str(self.repo), _configured=True, gates=[])
        self.cfg["workspace"]["dir"] = str(root / "wt")
        self.tr, self.calls, self.shipped = Tracker(), [], []
        self.tr.iss[7]["labels"].append("size:L")

    def claude(self, text, *, cwd, step, schema=None, resume=None, budget=None, cost_log=None, **kw):
        self.calls.append({"step": step, "text": text, "kw": kw})
        if step.startswith("plan"):
            return {"plan": f"PLAN-{len(self.calls)}: edit x.py", "injection": None}, "sidp"
        (Path(cwd) / "x.py").write_text("x = 1\n")
        return {"summary": "s", "pr_sections": [], "lessons": [], "concerns": []}, "sid1"

    def loop(self):
        lp = Loop(self.cfg, claude=self.claude, tracker=self.tr)
        lp._quality_rounds = lambda run, ws, issue: None
        lp._ship = lambda run, ws, issue, impl, failure: self.shipped.append(issue["number"]) or run.set(status="pr_open") or True
        return lp

    def issue(self):
        return {**self.tr.get(7), "key": "#7", "blocked_by": []}

    def steps(self):
        return [c["step"] for c in self.calls]

    def test_l_ticket_posts_the_plan_and_stops(self):
        self.assertTrue(self.loop().do_ticket(self.issue()))
        self.assertEqual(self.steps(), ["plan"])
        kw = self.calls[0]["kw"]
        self.assertTrue(kw.get("lean"))
        self.assertEqual(kw.get("tools"), "Read,Grep,Glob")
        st = Run(self.cfg, 7)
        self.assertEqual((st["status"], st["plan_rounds"]), ("plan", 1))
        self.assertIn("PLAN-1", self.tr.comments[-1]["body"])
        self.assertIn(plan.marker(7, 1), self.tr.comments[-1]["body"])
        self.assertEqual(self.tr.labels[-1], ("wip", "needs_human"))
        self.assertEqual(self.shipped, [])

    def test_unanswered_plan_waits_without_llm(self):
        lp = self.loop()
        lp.do_ticket(self.issue())
        self.tr.comments.append(cm("1A", association="NONE"))
        self.assertTrue(lp.do_ticket(self.issue()))
        self.assertEqual(self.steps(), ["plan"])
        self.assertEqual(Run(self.cfg, 7)["status"], "plan")

    def test_approval_implements_with_the_plan(self):
        lp = self.loop()
        lp.do_ticket(self.issue())
        self.tr.comments.append(cm("1A"))
        lp.answered()
        self.assertEqual(self.steps(), ["plan", "implement"])
        in_block(self, self.calls[-1]["text"], "plan", "PLAN-1")
        self.assertIn("# Approved plan", self.calls[-1]["text"])
        st = Run(self.cfg, 7)
        self.assertIn("PLAN-1", (st.dir / "plan.md").read_text())
        self.assertEqual(st["plans"][-1]["verdict"], "approve")
        self.assertEqual(self.tr.labels[-1], ("needs_human", "wip"))
        self.assertEqual(self.shipped, [7])

    def test_change_plans_again_with_the_feedback(self):
        lp = self.loop()
        lp.do_ticket(self.issue())
        self.tr.comments.append(cm("1B FEEDBACK-X"))
        lp.answered()
        self.assertEqual(self.steps(), ["plan", "plan:2"])
        in_block(self, self.calls[-1]["text"], "feedback", "FEEDBACK-X")
        self.assertIn("PLAN-1", self.calls[-1]["text"])
        st = Run(self.cfg, 7)
        self.assertEqual((st["status"], st["plan_rounds"]), ("plan", 2))
        self.assertIn(plan.marker(7, 2), self.tr.comments[-1]["body"])
        self.assertEqual(self.shipped, [])

    def test_after_max_rounds_a_change_implements_with_the_feedback(self):
        self.cfg["loop"]["questions"]["max_rounds"] = 1
        lp = self.loop()
        lp.do_ticket(self.issue())
        self.tr.comments.append(cm("1B FEEDBACK-X"))
        lp.answered()
        self.assertEqual(self.steps(), ["plan", "implement"])
        self.assertIn("FEEDBACK-X", self.calls[-1]["text"])
        self.assertEqual(self.shipped, [7])

    def test_s_and_m_tickets_get_no_plan(self):
        self.tr.iss[7]["labels"] = ["ready-for-agent", "size:M"]
        self.loop().do_ticket(self.issue())
        self.assertEqual(self.steps(), ["implement"])
        self.assertEqual(self.shipped, [7])

    def test_plan_first_empty_turns_it_off(self):
        self.cfg["loop"]["plan_first"] = []
        self.loop().do_ticket(self.issue())
        self.assertEqual(self.steps(), ["implement"])

    def test_status_line(self):
        lp = self.loop()
        lp.do_ticket(self.issue())
        self.assertTrue(lp.status_lines()[-1].endswith("waiting for your plan approval on issue #7 (round 1)"))

    def test_refine_check_and_status_show_the_size(self):
        lp = self.loop()
        self.assertTrue(lp.refine(self.issue()))
        self.assertEqual(Run(self.cfg, 7)["refine"]["size"], {"size": "L", "source": "label"})
        self.assertTrue(any(line.startswith("READY") and line.endswith("(size L: plan first)") for line in lp.status_lines()))

    def test_a_round_posted_before_a_crash_is_not_posted_again(self):
        lp = self.loop()
        lp.do_ticket(self.issue())
        self.tr.comments.append(cm("1B FEEDBACK-X"))
        real = Run.set

        def crash(run, **kv):  # the process dies after posting round 2, before recording it
            if kv.get("plan_rounds") == 2:
                raise KeyboardInterrupt
            real(run, **kv)
        Run.set = crash
        try:
            with self.assertRaises(KeyboardInterrupt):
                lp.answered()
        finally:
            Run.set = real
        posted = len(self.tr.comments)
        lp.do_ticket(self.issue())  # the next run picks it up again
        self.assertEqual(len(self.tr.comments), posted)  # no second round-2 comment
        self.assertEqual(self.steps(), ["plan", "plan:2"])  # and no second plan call
        st = Run(self.cfg, 7)
        self.assertEqual((st["status"], st["plan_rounds"]), ("plan", 2))
        self.assertIn("PLAN-2", st["plans"][-1]["plan"])


if __name__ == "__main__":
    unittest.main()
