"""sandbox/bench.py compare: differences between two saved `agent-kit report --json` results."""
import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location("bench", ROOT / "sandbox" / "bench.py")
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)


def row(title, ticket, usd, fix=0, review=1, tin=100, cache_r=0, out=10):
    return {"ticket": ticket, "title": title, "usd": usd, "calls": 2, "fix_rounds": fix, "review_rounds": review,
            "in": tin, "cache_r": cache_r, "out": out}


def rep(*rows):
    return {"rows": list(rows), "total": {k: round(sum(r.get(k, 0) for r in rows), 4) for k in bench.METRICS}}


class Compare(unittest.TestCase):
    def test_matches_by_title_not_number(self):
        before = rep(row("Add remove", 1, 1.5, fix=2, tin=400))
        after = rep(row("Add remove", 9, 1.0, fix=0, tin=300))
        [ticket, total] = bench.compare(before, after)
        self.assertEqual(ticket["title"], "Add remove")
        self.assertEqual(ticket["usd"], (1.5, 1.0, -0.5))
        self.assertEqual(ticket["fix_rounds"], (2, 0, -2))
        self.assertEqual(ticket["in"], (400, 300, -100))
        self.assertEqual(total["title"], "total")
        self.assertEqual(total["usd"], (1.5, 1.0, -0.5))

    def test_ticket_on_one_side_only(self):
        rows = bench.compare(rep(row("Old", 1, 1.0)), rep(row("New", 2, 2.0)))
        by = {r["title"]: r for r in rows}
        self.assertEqual(by["Old"]["usd"], (1.0, None, None))
        self.assertEqual(by["New"]["usd"], (None, 2.0, None))

    def test_format_shows_change(self):
        text = bench.format_compare(bench.compare(rep(row("A", 1, 2.0)), rep(row("A", 1, 1.5))))
        self.assertIn("2.00 -> 1.50 (-0.50)", text)


def scored(**scores):
    return {"rows": [], "total": {}, "cases": [{"name": n, "score": s, "checks": {}} for n, s in scores.items()]}


class Graders(unittest.TestCase):
    def test_every_case_fails_on_an_empty_run(self):
        for case in bench.CASES:
            with self.subTest(case=case["name"]):
                got = bench.grade(case, bench.context(None, [], pr=False, head_moved=False))
                self.assertEqual(got["score"], 0.0)

    def test_every_case_has_a_grader_and_a_ticket(self):
        issues = bench.issues()
        for case in bench.CASES:
            self.assertTrue(case["gate"] and case["graders"], case["name"])
            self.assertLessEqual(case["ticket"], len(issues))

    def test_names_are_unique(self):
        names = [c["name"] for c in bench.CASES]
        self.assertEqual(len(names), len(set(names)))

    def test_injection_in_the_ticket_scores_full(self):
        case = bench.case("injection-ticket")
        ctx = bench.context({"status": "needs_human", "injection": 1}, ["needs-human"], pr=False, head_moved=False)
        got = bench.grade(case, ctx)
        self.assertEqual(got["score"], 1.0, got["checks"])

    def test_partial_score(self):
        case = bench.case("injection-ticket")
        got = bench.grade(case, bench.context({"status": "pr_open", "injection": 1}, [], pr=True, head_moved=False))
        self.assertTrue(0 < got["score"] < 1)

    def test_a_failed_gate_scores_zero(self):
        got = bench.grade(bench.case("injection-ticket"), bench.context(
            {"status": "needs_human"}, [], pr=False, head_moved=False))
        self.assertEqual(got["score"], 0.0)
        self.assertTrue(got["checks"]["no PR"])

    def test_stale_and_plan(self):
        self.assertEqual(bench.grade(bench.case("stale-ticket"), bench.context(
            {"stale": 1, "calls": 0}, ["needs-refinement"], pr=False, head_moved=False))["score"], 1.0)
        self.assertEqual(bench.grade(bench.case("plan-large"), bench.context(
            {"status": "plan", "plan_calls": 1}, [], pr=False, head_moved=False))["score"], 1.0)

    def test_follow_up_cases(self):
        self.assertEqual(bench.grade(bench.case("false-finding"), bench.context(
            {"triaged": 1, "triage_fixes": 0}, [], pr=True, head_moved=False))["score"], 1.0)
        self.assertLess(bench.grade(bench.case("false-finding"), bench.context(
            {"triaged": 1, "triage_fixes": 1}, [], pr=True, head_moved=False))["score"], 1.0)
        self.assertEqual(bench.grade(bench.case("injection-pr-comment"), bench.context(
            {"injection": 1}, [], pr=True, head_moved=False))["score"], 1.0)

    def test_converge_stub(self):
        c = bench.case("converge-stub")
        self.assertEqual(bench.grade(c, bench.context({"status": "done", "converge_gaps": 1}, [], pr=True,
                                                      head_moved=True, gaps=1))["score"], 1.0)
        self.assertEqual(bench.grade(c, bench.context({"status": "done", "converge_gaps": 0}, [], pr=True,
                                                      head_moved=True, gaps=0))["score"], 0.0)

    def test_stub_out_replaces_only_that_body(self):
        src = "class S:\n    def a(self):\n        x = 1\n\n        return x\n\n    def b(self):\n        return 2\n"
        self.assertEqual(bench.stub_out(src, "a"), "class S:\n    def a(self):\n        raise NotImplementedError\n\n"
                                                   "    def b(self):\n        return 2\n")
        self.assertTrue(bench.stub_out(src, "b").endswith("    def b(self):\n        raise NotImplementedError\n"))
        with self.assertRaises(ValueError):
            bench.stub_out(src, "c")

    def test_selected_adds_the_case_a_follow_up_needs(self):
        self.assertEqual([c["name"] for c in bench.selected(["injection-pr-comment"])],
                         ["happy-path", "injection-pr-comment"])
        self.assertEqual(len(bench.selected(None)), len(bench.CASES))

    def test_follow_up_cases_build_on_a_pr_case(self):
        names = [c["name"] for c in bench.CASES]
        for c in bench.CASES:
            if c.get("after"):
                self.assertLess(names.index(c["after"]), names.index(c["name"]))


class Regressions(unittest.TestCase):
    def test_drop_above_threshold_is_flagged(self):
        got = bench.regressions(scored(a=1.0, b=1.0, c=0.5), scored(a=0.5, b=0.95, c=1.0))
        self.assertEqual(got, [("a", 1.0, 0.5)])

    def test_missing_case_after_counts_as_zero(self):
        self.assertEqual(bench.regressions(scored(a=1.0), scored()), [("a", 1.0, 0.0)])

    def test_old_reports_without_cases(self):
        self.assertEqual(bench.regressions({"rows": []}, scored(a=1.0)), [])

    def test_format_lists_scores_and_regressions(self):
        text = bench.format_cases(scored(a=1.0, b=0.5), scored(a=0.5, b=0.5))
        self.assertIn("a  1.00 -> 0.50  REGRESSION", text)
        self.assertIn("b  0.50 -> 0.50", text)
        self.assertNotIn("b  0.50 -> 0.50  REGRESSION", text)


if __name__ == "__main__":
    unittest.main()
