"""The ticket loop as an ordered list of stages (loop.stages).
Run: python3 -m unittest tests.test_stages"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentkit import stages  # noqa: E402
from agentkit.stages import BLOCKED, DONE, REVIEW, SKIPPED, Result, Stage  # noqa: E402


class Fake(Stage):
    def __init__(self, name, result=None, optional=False, final=False, resumable=False):
        self.name, self.optional, self.final, self.resumable = name, optional, final, resumable
        self.result, self.calls = result or Result(DONE), 0

    def run(self, ctx):
        self.calls += 1
        ctx.setdefault("ran", []).append(self.name)
        return self.result


class Rec:
    """The runner's view of state.json: `stages` rows and the worktree head."""

    def __init__(self, rows=None, head="h1"):
        self.rows, self.head = list(rows or []), head

    def record(self, row):
        self.rows.append(row)


def built(names, **kw):
    return [Fake(n, **kw.get(n, {})) for n in names]


class Order(unittest.TestCase):
    def test_default_is_the_builtin_order(self):
        seq = stages.order(built(["a", "b", "c"]), {})
        self.assertEqual([s.name for s in seq], ["a", "b", "c"])

    def test_added_stage_goes_after_its_point(self):
        seq = stages.order(built(["a", "b", "c"]), {"add": [{"name": "docs", "after": "a", "run": "make docs"}]})
        self.assertEqual([s.name for s in seq], ["a", "docs", "b", "c"])
        self.assertTrue(seq[1].optional)

    def test_two_added_after_the_same_point_keep_config_order(self):
        seq = stages.order(built(["a", "b"]), {"add": [{"name": "x", "after": "a", "run": "x"},
                                                       {"name": "y", "after": "a", "run": "y"}]})
        self.assertEqual([s.name for s in seq], ["a", "x", "y", "b"])

    def test_disabled_flags_optional_stages_only(self):
        seq = stages.order(built(["a", "b"], b={"optional": True}), {"disable": ["a", "b"]})
        self.assertEqual([(s.name, stages.disabled(s, {"disable": ["a", "b"]})) for s in seq],
                         [("a", False), ("b", True)])

    def test_problems_name_unknown_points_core_disables_and_bad_entries(self):
        msgs = stages.problems(["a", "b"], {"b"}, {"disable": ["b", "zzz"], "add": [
            {"name": "x", "after": "nope", "run": "x"}, {"name": "y", "after": "a"},
            {"name": "a", "after": "a", "run": "z"}, {"name": "w", "after": "a", "run": "r", "prompt": "p"}]})
        joined = "\n".join(msgs)
        for part in ("`b` is not optional", "`zzz`", "`nope`", "`y` needs run or prompt", "`a` is taken",
                     "`w` has both"):
            self.assertIn(part, joined)
        self.assertEqual(stages.problems(["a"], {"a"}, {}), [])

    def test_nothing_goes_after_the_last_builtin(self):
        msgs = stages.config_problems({"add": [{"name": "late", "after": "ship", "run": "x"}]})
        self.assertIn("`late` goes after `ship`", "\n".join(msgs))
        seq = stages.order(built(list(stages.BUILTIN)), {"add": [{"name": "late", "after": "ship", "run": "x"}]})
        self.assertNotIn("late", [s.name for s in seq])

    def test_bad_entries_are_left_out_of_the_order(self):
        seq = stages.order(built(["a"]), {"add": [{"name": "x", "after": "nope", "run": "x"}]})
        self.assertEqual([s.name for s in seq], ["a"])


class Runner(unittest.TestCase):
    def test_runs_in_order_and_records_each_result(self):
        rec, ctx = Rec(), {}
        res = stages.run_all(built(["a", "b"]), ctx, rec, {})
        self.assertEqual(ctx["ran"], ["a", "b"])
        self.assertEqual(res.status, DONE)
        self.assertEqual([(r["stage"], r["result"]) for r in rec.rows], [("a", DONE), ("b", DONE)])
        self.assertTrue(all(r["ts"] for r in rec.rows))

    def test_stops_at_review_and_blocked(self):
        for status in (REVIEW, BLOCKED):
            rec, ctx = Rec(), {}
            seq = built(["a", "b"], a={"result": Result(status, "why", owner="user")})
            res = stages.run_all(seq, ctx, rec, {})
            self.assertEqual((ctx["ran"], res.status, res.reason, res.stage), (["a"], status, "why", "a"))
            self.assertEqual(rec.rows[-1]["owner"], "user")

    def test_final_stage_still_runs_after_blocked_not_after_review(self):
        rec, ctx = Rec(), {}
        seq = built(["a", "b", "ship"], a={"result": Result(BLOCKED, "gates")}, ship={"final": True})
        stages.run_all(seq, ctx, rec, {})
        self.assertEqual(ctx["ran"], ["a", "ship"])
        ctx = {}
        seq = built(["a", "ship"], a={"result": Result(REVIEW, "asked")}, ship={"final": True})
        stages.run_all(seq, ctx, Rec(), {})
        self.assertEqual(ctx["ran"], ["a"])

    def test_disabled_stage_is_skipped_and_logged(self):
        rec, ctx = Rec(), {}
        stages.run_all(built(["a", "b"], a={"optional": True}), ctx, rec, {"disable": ["a"]})
        self.assertEqual(ctx["ran"], ["b"])
        self.assertEqual((rec.rows[0]["stage"], rec.rows[0]["result"]), ("a", SKIPPED))
        self.assertIn("disabled", rec.rows[0]["reason"])

    def test_resume_skips_a_resumable_stage_done_at_the_same_head(self):
        rows = [{"ts": 1, "stage": "a", "result": DONE, "head": "h1"}]
        ctx = {}
        seq = built(["a", "b"], a={"resumable": True})
        stages.run_all(seq, ctx, Rec(rows, head="h1"), {})
        self.assertEqual(ctx["ran"], ["b"])

    def test_resume_reruns_when_the_head_moved_or_the_stage_is_not_resumable(self):
        rows = [{"ts": 1, "stage": "a", "result": DONE, "head": "h0"}, {"ts": 1, "stage": "b", "result": DONE, "head": "h1"}]
        ctx = {}
        stages.run_all(built(["a", "b"], a={"resumable": True}), ctx, Rec(rows, head="h1"), {})
        self.assertEqual(ctx["ran"], ["a", "b"])

    def test_resumed_blocked_result_is_replayed_without_running(self):
        rows = [{"ts": 1, "stage": "a", "result": BLOCKED, "reason": "gates", "details": "d", "head": "h1"}]
        ctx = {}
        res = stages.run_all(built(["a", "ship"], a={"resumable": True}, ship={"final": True}), ctx, Rec(rows), {})
        self.assertEqual(ctx["ran"], ["ship"])
        self.assertEqual((res.status, res.reason, res.details), (BLOCKED, "gates", "d"))

    def test_a_stage_that_raises_is_recorded_blocked_and_the_error_goes_on(self):
        class Boom(Fake):
            def run(self, ctx):
                raise RuntimeError("no worktree")
        rec = Rec()
        with self.assertRaises(RuntimeError):
            stages.run_all([Boom("a"), Fake("b")], {}, rec, {})
        self.assertEqual((rec.rows[0]["stage"], rec.rows[0]["result"], rec.rows[0]["reason"]), ("a", BLOCKED, "no worktree"))
        self.assertEqual(len(rec.rows), 1)

    def test_a_replayed_result_keeps_its_data(self):
        rows = [{"ts": 1, "stage": "a", "result": BLOCKED, "reason": "r", "data": {"reason": "r", "kind": "x"}, "head": "h1"}]
        res = stages.run_all(built(["a"], a={"resumable": True}), {}, Rec(rows), {})
        self.assertEqual(res.data, {"reason": "r", "kind": "x"})

    def test_an_exception_may_name_its_stage_result(self):
        class Stop(RuntimeError):
            stage_status = REVIEW

        class Boom(Fake):
            def run(self, ctx):
                raise Stop("injection reported")
        rec = Rec()
        with self.assertRaises(Stop):
            stages.run_all([Boom("a")], {}, rec, {})
        self.assertEqual((rec.rows[0]["result"], rec.rows[0]["owner"]), (REVIEW, "user"))

    def test_last_row_of_a_stage_wins(self):
        rows = [{"ts": 1, "stage": "a", "result": DONE, "head": "h1"},
                {"ts": 2, "stage": "a", "result": BLOCKED, "reason": "x", "head": "h2"}]
        self.assertEqual(stages.last(rows, "a")["result"], BLOCKED)
        self.assertIsNone(stages.last(rows, "b"))


class Lines(unittest.TestCase):
    def test_log_lines_show_each_stage_result(self):
        rows = [{"ts": 1, "stage": "workspace", "result": DONE},
                {"ts": 2, "stage": "triage", "result": SKIPPED, "reason": "disabled in loop.stages"},
                {"ts": 3, "stage": "quality", "result": BLOCKED, "reason": "gates still failing", "owner": "user"}]
        self.assertEqual(stages.lines(rows), [
            "workspace: done", "triage: skipped (disabled in loop.stages)",
            "quality: blocked (gates still failing; unblock: user)"])
        self.assertEqual(stages.lines([]), [])


class Shown(unittest.TestCase):
    def test_agent_kit_log_has_a_stages_section(self):
        from agentkit import report
        state = {"stages": [{"ts": 1, "stage": "quality", "result": DONE}]}
        self.assertEqual(report.run_lines(state)[-2:], ["## stages", "quality: done"])

    def test_doctor_names_loop_stages_problems(self):
        import copy
        from agentkit import doctor
        from agentkit.config import DEFAULTS
        cfg = copy.deepcopy(DEFAULTS)
        ctx = doctor.Ctx(cfg, None, False, {})
        self.assertEqual([(r["ok"], r["warn"]) for r in doctor.check_stages(ctx)], [(True, False)])
        cfg["loop"]["stages"] = {"disable": ["quality"], "add": [{"name": "docs", "after": "nowhere", "run": "x"}]}
        got = doctor.check_stages(ctx)
        self.assertEqual(len(got), 2)
        self.assertTrue(all(r["warn"] for r in got))
        self.assertIn("`quality` is not optional", got[0]["hint"] + got[1]["hint"])

    def test_builtin_names_match_the_loop(self):
        import copy
        from agentkit.config import DEFAULTS
        from agentkit.loop import Loop
        lp = Loop.__new__(Loop)
        lp.cfg = copy.deepcopy(DEFAULTS)
        self.assertEqual(tuple(s.name for s in lp.stage_list()), stages.BUILTIN)
        self.assertEqual({s.name for s in lp.stage_list() if s.optional}, set(stages.OPTIONAL))


from test_failure_states import Repo  # noqa: E402


class InLoop(Repo):
    """The real Loop on a throwaway repo: a fake claude that writes a change and passes review."""

    def setUp(self):
        super().setUp()
        self.change, self.steps, self.shipped = True, [], []

    def claude(self, text, *, cwd, step, cost_log=None, **kw):
        self.steps.append(step)
        if step.startswith("stage:"):
            return {"ok": False, "reason": "the README is not updated", "injection": []}, None
        return super().claude(text, cwd=cwd, step=step, cost_log=cost_log, **kw)

    def ship_to(self, lp):
        lp._ship = lambda run, ws, issue, impl, failure: self.shipped.append(failure) or not failure
        return lp

    def stages_of(self, run):
        return [(r["stage"], r["result"]) for r in run["stages"]]

    def test_a_crash_after_quality_resumes_at_ship_without_a_new_review(self):
        lp = self.loop()
        lp._ship = lambda *a: (_ for _ in ()).throw(RuntimeError("push: connection reset"))
        with self.assertRaises(RuntimeError):
            self.run_ticket(lp)
        self.assertEqual(self.steps.count("review"), 1)
        ok, run = self.run_ticket(self.ship_to(self.loop()))
        self.assertTrue(ok)
        self.assertEqual(self.steps.count("review"), 1)  # quality replayed, not run again
        self.assertEqual(self.shipped, [None])
        self.assertIn("stage quality: done at this head before", self.log)
        self.assertEqual(self.stages_of(run)[-2:], [("questions", DONE), ("ship", DONE)])

    def test_a_config_added_command_stage_runs_after_its_point(self):
        self.cfg["loop"]["stages"] = {"disable": [], "add": [{"name": "docs", "after": "quality", "run": "true"}]}
        ok, run = self.run_ticket(self.ship_to(self.loop()))
        self.assertTrue(ok)
        self.assertEqual([s for s, _ in self.stages_of(run)],
                         ["workspace", "triage", "plan", "implement", "questions", "quality", "docs", "ship"])
        self.assertIn("stage docs: `true` exit 0", self.log)

    def test_a_failing_added_stage_ships_as_needs_a_human(self):
        self.cfg["loop"]["stages"] = {"disable": [], "add": [{"name": "docs", "after": "quality", "run": "./missing.sh"}]}
        ok, run = self.run_ticket(self.ship_to(self.loop()))
        self.assertFalse(ok)
        self.assertIn("stage docs: `./missing.sh` exited 127", self.shipped[0]["reason"])
        self.assertIn(("docs", BLOCKED), self.stages_of(run))

    def test_a_stage_failing_after_implement_still_ships_a_draft(self):
        self.cfg["loop"]["stages"] = {"add": [{"name": "lint", "after": "implement", "run": "false"}]}
        ok, run = self.run_ticket(self.ship_to(self.loop()))
        self.assertFalse(ok)
        self.assertIn("stage lint: `false` exited 1", self.shipped[0]["reason"])
        self.assertNotIn("quality", [s for s, _ in self.stages_of(run)])

    def test_a_prompt_stage_is_one_lean_call_and_its_no_blocks(self):
        self.cfg["loop"]["stages"] = {"add": [{"name": "docs", "after": "quality", "prompt": "README lists every command"}]}
        ok, run = self.run_ticket(self.ship_to(self.loop()))
        self.assertFalse(ok)
        self.assertIn("stage:docs", self.steps)
        self.assertIn("the README is not updated", self.shipped[0]["reason"])

    def test_a_disabled_optional_stage_is_skipped_and_logged(self):
        self.cfg["loop"]["stages"] = {"disable": ["triage"], "add": []}
        ok, run = self.run_ticket(self.ship_to(self.loop()))
        self.assertTrue(ok)
        self.assertIn(("triage", SKIPPED), self.stages_of(run))
        self.assertIn("stage triage: skipped (disabled in loop.stages)", self.log)


if __name__ == "__main__":
    unittest.main()
