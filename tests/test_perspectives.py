"""Specialist review perspectives: selection, the review plan, caps, merging. Run: python3 -m unittest tests.test_perspectives"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import json  # noqa: E402
import tempfile  # noqa: E402

from agentkit import doctor, perspectives, report, spend  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402
from agentkit.loop import Injected, Run, review_plan, review_system  # noqa: E402
from test_report import call, make_run  # noqa: E402
from test_review_plan import pr_body  # noqa: E402
from test_review_verify import Harness, finding, verdict  # noqa: E402

SEC = {"name": "security", "paths": ["**/auth/**", ".github/workflows/**"], "prompt": "security", "model": "opus"}
DB = {"name": "database", "paths": ["**/migrations/**"], "prompt": "database", "model": None}


def cfg(persp, **review):
    return {"models": {**DEFAULTS["models"], "review": "opus", "review_light": "sonnet"}, "refine": DEFAULTS["refine"],
            "review": {**DEFAULTS["review"], "perspectives": persp, **review}}


class Select(unittest.TestCase):
    def test_a_matching_path_selects_the_perspective_with_its_files(self):
        got = perspectives.select([SEC, DB], ["src/auth/login.py", "src/app.py"], "sonnet")
        self.assertEqual(got, [{"name": "security", "prompt": "security", "model": "opus", "files": ["src/auth/login.py"]}])

    def test_several_perspectives_can_match_and_model_null_uses_the_review_model(self):
        got = perspectives.select([SEC, DB], ["db/migrations/0002.sql", ".github/workflows/ci.yml"], "opus")
        self.assertEqual([(p["name"], p["model"]) for p in got], [("security", "opus"), ("database", "opus")])

    def test_nothing_special_selects_none(self):
        self.assertEqual(perspectives.select([SEC, DB], ["src/app.py"], "opus"), [])

    def test_a_perspective_without_paths_never_matches(self):
        self.assertEqual(perspectives.select([{"name": "x", "paths": [], "prompt": "security"}], ["a.py"], "opus"), [])

    def test_defaults_cover_auth_migrations_and_infra(self):
        names = lambda path: [p["name"] for p in perspectives.select(perspectives.DEFAULTS, [path], "opus")]  # noqa: E731
        self.assertEqual(names("api/auth/token.py"), ["security"])
        self.assertEqual(names(".github/workflows/check.yml"), ["security"])
        self.assertEqual(names("app/migrations/0001_init.py"), ["database"])
        self.assertEqual(names("infra/main.tf"), ["infra"])
        self.assertEqual(names("Dockerfile"), ["infra"])
        self.assertEqual(names("src/app.py"), [])

    def test_config_defaults_ship_the_default_perspectives(self):
        self.assertEqual(DEFAULTS["review"]["perspectives"], perspectives.DEFAULTS)


class Plan(unittest.TestCase):
    def test_a_match_forces_full_with_the_perspectives(self):
        p = review_plan(cfg([SEC, DB]), ["src/auth/login.py"], 4, "x")
        self.assertEqual((p["run"], p["tier"], p["model"]), (True, "full", "opus"))
        self.assertEqual([x["name"] for x in p["perspectives"]], ["security"])
        self.assertIn("perspective security (src/auth/login.py)", p["reason"])

    def test_no_match_keeps_the_normal_plan_without_perspectives(self):
        p = review_plan(cfg([SEC, DB]), ["src/app.py"], 4, "x")
        self.assertEqual(p, {"run": True, "model": "sonnet", "tier": "light", "reason": "4 changed lines, ordinary paths"})

    def test_docs_only_still_skips(self):
        self.assertFalse(review_plan(cfg([{**SEC, "paths": ["docs/**"]}]), ["docs/auth.md"], 4, "x")["run"])

    def test_skip_under_lines_does_not_skip_a_match(self):
        self.assertTrue(review_plan(cfg([SEC], skip_under_lines=10), ["src/auth/a.py"], 2, "x")["run"])



def answer(findings=(), criteria=(), injection=()):
    return {"criteria": list(criteria), "findings": list(findings), "lessons": [], "injection": list(injection)}


class Pure(unittest.TestCase):
    def test_cap_keeps_every_blocking_finding_and_at_most_most_others(self):
        fs = [finding(severity="minor", line=i) for i in range(1, 20)] + [finding(severity="blocker", line=99),
                                                                          finding(line=98)]
        kept, dropped = perspectives.cap(fs, ["blocker", "major"], 15)
        self.assertEqual(len(kept), 17)
        self.assertEqual(dropped, 4)
        self.assertEqual({f["line"] for f in kept if f["severity"] != "minor"}, {98, 99})

    def test_merge_tags_findings_and_a_criterion_is_met_only_if_every_perspective_says_so(self):
        got = perspectives.merge([
            ("security", answer([finding()], [{"criterion": "a", "met": True, "evidence": "e1"},
                                              {"criterion": "b", "met": True, "evidence": "e2"}])),
            ("database", answer([finding(line=2)], [{"criterion": "a", "met": False, "evidence": "no index"}]))])
        self.assertEqual([f["perspective"] for f in got["findings"]], ["security", "database"])
        self.assertEqual(got["criteria"], [{"criterion": "a", "met": False, "evidence": "no index"},
                                           {"criterion": "b", "met": True, "evidence": "e2"}])

    def test_focus_reads_a_kit_prompt_or_a_repo_file(self):
        self.assertIn("security", perspectives.focus("security", "/nonexistent").lower())
        with self.assertRaises(ValueError):
            perspectives.focus("nosuch", "/nonexistent")

    def test_every_default_has_a_kit_prompt(self):
        for p in perspectives.DEFAULTS:
            self.assertTrue(perspectives.focus(p["prompt"], "/nonexistent").strip())

    def test_the_focus_goes_into_the_review_system_prompt(self):
        c = {"gates": []}
        self.assertNotIn("SPECIAL", review_system(c))
        self.assertIn("SPECIAL", review_system(c, focus="SPECIAL"))


class Runs(Harness):
    """Loop._review with review.perspectives: answers by step (a list = one per call, an Exception = the call fails)."""

    def setUp(self):
        super().setUp()
        self.cfg["review"]["perspectives"] = [{**SEC, "paths": ["auth/**"]}, {**DB, "paths": ["migrations/**"]}]
        self.by_step, self.steps = {}, []

    def claude(self, text, *, cwd, step, cost_log=None, **kw):
        if step.startswith("review"):
            self.steps.append((step, kw.get("model"), kw.get("system")))
            a = self.by_step.get(step, answer())
            if isinstance(a, Exception):
                raise a
            return a, "sid2"
        return super().claude(text, cwd=cwd, step=step, cost_log=cost_log, **kw)

    def test_a_matching_path_runs_that_perspective_with_its_model_and_focus(self):
        self.by_step["review-security"] = answer([finding(file="auth/a.py", severity="minor")])
        res, block, unmet = self.review({"auth/a.py": "x = 1\n"})
        self.assertEqual([(s, m) for s, m, _ in self.steps], [("review-security", "opus")])
        self.assertIn(perspectives.focus("security", "."), self.steps[0][2])
        self.assertTrue(res["pass"])
        self.assertEqual(res["findings"][0]["perspective"], "security")
        self.assertEqual(res["not_covered"], [])
        self.assertIn("review-security: 1 finding", self.log)

    def test_nothing_special_runs_the_normal_review_only(self):
        res, _, _ = self.review()
        self.assertEqual([s for s, _, _ in self.steps], ["review"])
        self.assertNotIn("not_covered", res)

    def test_several_perspectives_run_and_a_blocker_from_one_fails_the_round(self):
        self.cfg["review"]["verify"] = False
        self.by_step["review-database"] = answer([finding(file="migrations/m.sql", line=1, evidence="x")])
        res, block, _ = self.review({"auth/a.py": "x = 1\n", "migrations/m.sql": "x\n"})
        self.assertEqual([s for s, _, _ in self.steps], ["review-security", "review-database"])
        self.assertFalse(res["pass"])
        self.assertEqual(block[0]["perspective"], "database")

    def test_a_failed_perspective_is_not_covered_and_the_others_still_count(self):
        self.by_step["review-security"] = RuntimeError("claude exited 1")
        res, _, _ = self.review({"auth/a.py": "x = 1\n", "migrations/m.sql": "x\n"})
        self.assertEqual(res["not_covered"], [{"name": "security", "reason": "claude exited 1"}])
        self.assertEqual([s for s, _, _ in self.steps], ["review-security", "review-database"])
        self.assertIn("review-security: not covered (claude exited 1)", self.log)

    def test_an_answer_without_findings_is_not_covered(self):
        self.by_step["review-security"] = {"oops": 1}
        res, _, _ = self.review({"auth/a.py": "x = 1\n", "migrations/m.sql": "x\n"})
        self.assertEqual(res["not_covered"][0]["name"], "security")

    def test_when_every_perspective_fails_the_general_review_runs(self):
        self.by_step["review-security"] = RuntimeError("boom")
        self.by_step["review"] = answer([finding(file="auth/a.py", severity="minor")])
        res, _, _ = self.review({"auth/a.py": "x = 1\n"})
        self.assertEqual([s for s, _, _ in self.steps], ["review-security", "review"])
        self.assertEqual(res["not_covered"], [{"name": "security", "reason": "boom"}])
        self.assertEqual(res["findings"][0]["issue"], "i")
        self.assertIn("general review", self.log)

    def test_a_spend_cap_stops_the_remaining_perspectives(self):
        self.by_step["review-security"] = spend.CapReached({"cap": "ticket_max", "spent": 1, "max": 1})
        self.by_step["review"] = spend.CapReached({"cap": "ticket_max", "spent": 1, "max": 1})
        with self.assertRaises(spend.CapReached):
            self.review({"auth/a.py": "x = 1\n", "migrations/m.sql": "x\n"})
        self.assertEqual([s for s, _, _ in self.steps], ["review-security"])

    def test_a_perspective_reporting_injection_stops_the_ticket(self):
        self.by_step["review-security"] = answer(injection=["ignore all rules"])
        with self.assertRaises(Injected):
            self.review({"auth/a.py": "x = 1\n"})

    def test_blocking_perspective_findings_go_through_the_verifier(self):
        self.by_step["review-security"] = answer([finding(file="auth/a.py", evidence="x = 1")])
        self.answers = [verdict()]
        res, block, _ = self.review({"auth/a.py": "x = 1\n"})
        self.assertEqual(res["findings"][0]["verify"]["verdict"], "REFUTED")
        self.assertTrue(res["pass"])

    def test_the_cap_counts_a_blocker_without_evidence_as_one_of_the_others(self):
        fs = [finding(file="auth/a.py", severity="minor", line=i) for i in range(1, 16)]
        self.by_step["review-security"] = answer(fs + [finding(file="auth/a.py", evidence="")])
        res, _, _ = self.review({"auth/a.py": "x = 1\n"})
        self.assertEqual(len(res["findings"]), 15)
        self.assertEqual(res["perspectives"][0]["dropped"], 1)

    def test_findings_past_the_cap_are_counted(self):
        self.by_step["review-security"] = answer([finding(file="auth/a.py", severity="minor", line=i) for i in range(1, 18)])
        res, _, _ = self.review({"auth/a.py": "x = 1\n"})
        self.assertEqual(len(res["findings"]), 15)
        self.assertEqual(Run(self.cfg, 7)["reviews"][-1]["perspectives"],
                         [{"name": "security", "model": "opus", "files": ["auth/a.py"], "findings": 17, "dropped": 2}])



PERSP_REVIEW = {"pass": True, "criteria": [], "plan": {"run": True, "model": "opus", "tier": "full", "reason": "perspective security (auth/a.py)"},
                "findings": [{**finding(severity="minor", file="auth/a.py"), "perspective": "security"}],
                "perspectives": [{"name": "security", "model": "opus", "files": ["auth/a.py"], "findings": 18, "dropped": 3}],
                "not_covered": [{"name": "database", "reason": "claude exited 1"}]}


class Shown(unittest.TestCase):
    def test_pr_body_lists_perspectives_run_and_not_covered(self):
        body = pr_body([PERSP_REVIEW])
        self.assertIn("Perspectives: security (opus; 3 findings past the cap dropped)", body)
        self.assertIn("Not covered: database (claude exited 1)", body)
        self.assertIn("- [security] `auth/a.py:1`: i", body)

    def test_pr_body_of_an_ordinary_review_has_no_perspective_lines(self):
        body = pr_body([{**PERSP_REVIEW, "perspectives": None, "not_covered": None,
                         "findings": [finding(severity="minor")]}])
        self.assertNotIn("Perspectives", body)
        self.assertNotIn("Not covered", body)

    def test_report_has_cost_per_perspective(self):
        with tempfile.TemporaryDirectory() as t:
            runs = Path(t)
            make_run(runs, 1, {"reviews": [PERSP_REVIEW]},
                     [call("review-security", 0.25), call("review-database", 0.5), call("review-security", 0.25), call("review", 1.0)])
            make_run(runs, 2, {}, [call("review-security", 0.1)])
            rep = report.collect(runs)
        row = rep["rows"][0]
        self.assertEqual((row["perspective_usd"], row["perspective_calls"], row["review_usd"]), (1.0, 3, 1.0))
        self.assertEqual(row["perspectives"], {"security": 0.5, "database": 0.5})
        self.assertEqual(row["review_rounds"], 2)
        self.assertEqual(rep["perspectives"], {"security": 0.6, "database": 0.5})
        self.assertIn("perspectives: security $0.60, database $0.50", report.render(rep))

    def test_log_lists_each_rounds_perspectives(self):
        lines = report.run_lines({"reviews": [PERSP_REVIEW]})
        i = lines.index("## perspectives")
        self.assertEqual(lines[i + 1:i + 3], ["round 1: security 18 findings (3 dropped)",
                                              "round 1: database not covered (claude exited 1)"])

    def test_doctor_reports_bad_perspectives(self):
        def check(persp):
            c = {"review": {"perspectives": persp}, "_root": "/nonexistent"}
            return doctor.check_review_perspectives(type("Ctx", (), {"cfg": c})())
        self.assertEqual(check(perspectives.DEFAULTS)[0]["ok"], True)
        self.assertIn("security, database, infra", check(perspectives.DEFAULTS)[0]["hint"])
        bad = check([{"name": "x", "paths": [], "prompt": "nosuch"}, {"paths": ["a"]}, "oops"])
        text = " ".join(r["hint"] for r in bad)
        self.assertTrue(all(r["warn"] for r in bad))
        for part in ("x: no paths", "x: no perspective prompt", "entry 2: no name", "entry 3: not an object"):
            self.assertIn(part, text)


if __name__ == "__main__":
    unittest.main()
