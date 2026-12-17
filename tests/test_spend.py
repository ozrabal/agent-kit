"""spend: caps per ticket and per run, gate-fix rounds per ticket, turn limits (#45)."""
import copy
import io
import json
import subprocess
import sys
import tempfile
import os
import unittest
from contextlib import redirect_stderr
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import doctor, kb, llm, report, spend  # noqa: E402
from agentkit.config import DEFAULTS, runs_dir  # noqa: E402
from agentkit.loop import Loop, Run  # noqa: E402
from fake_tracker import FakeTrackerBase  # noqa: E402


def config(**over):
    cfg = copy.deepcopy(DEFAULTS)
    for k, v in over.items():
        cfg[k] = {**cfg[k], **v} if isinstance(v, dict) and isinstance(cfg.get(k), dict) else v
    cfg["guard"] = {**cfg["guard"], "required": False}  # the guard-hooks refusal has its own tests (test_failure_states.GuardHooksRequired)
    return cfg


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


class NoIssues:
    def issues(self, refresh=False):
        return {}

    def candidates(self):
        return []


class Visible(unittest.TestCase):
    """`doctor` and `run --dry-run` show the caps in effect."""

    def test_line_gives_caps_rounds_and_turn_limits(self):
        self.assertEqual(spend.line(config()),
                         "ticket_max $20.00, run_max none; gate-fix rounds 2 per pass, 6 per ticket; max_turns none")
        cfg = config(budget_usd={"ticket_max": None, "run_max": 50},
                     limits={"max_turns": {"implement": 60, "fix": 30}})
        self.assertEqual(spend.line(cfg),
                         "ticket_max none, run_max $50.00; gate-fix rounds 2 per pass, 6 per ticket; "
                         "max_turns implement 60, fix 30")

    def test_problem_for_caps_that_cut_a_step_or_end_a_run_early(self):
        self.assertEqual(spend.problem(config()), "")
        self.assertIn("below budget_usd.implement ($8.00)", spend.problem(config(budget_usd={"ticket_max": 5})))
        self.assertIn("run_max ($10.00) is below budget_usd.ticket_max ($20.00)",
                      spend.problem(config(budget_usd={"run_max": 10})))
        self.assertIn("must be a positive number or null", spend.problem(config(budget_usd={"ticket_max": 0})))
        self.assertIn("loop.max_fix_rounds_ticket (1) is below loop.max_fix_rounds (2)",
                      spend.problem(config(loop={"max_fix_rounds_ticket": 1})))
        self.assertIn("limits.max_turns.review must be a positive whole number",
                      spend.problem(config(limits={"max_turns": {"review": "ten"}})))

    def test_doctor_shows_the_caps_and_warns_on_a_problem(self):
        cfg = {**config(), "_root": "."}
        r = doctor.check_spend(doctor.Ctx(cfg, None, None, None))[0]
        self.assertEqual((r["name"], r["ok"], r["warn"], r["hint"]), ("spend", True, False, spend.line(cfg)))
        cfg["budget_usd"] = {**cfg["budget_usd"], "ticket_max": 5}
        r = doctor.check_spend(doctor.Ctx(cfg, None, None, None))[0]
        self.assertTrue(r["warn"])
        self.assertIn("below budget_usd.implement", r["hint"])

    def test_dry_run_logs_the_line(self):
        with tempfile.TemporaryDirectory() as d:
            git(d, "init", "-q")
            c = {**config(), "_root": d}
            c["loop"]["refine"] = "off"
            err = io.StringIO()
            with redirect_stderr(err):
                Loop(c, claude=None, tracker=NoIssues(), environ={"PATH": "/bin"}).run(dry=True)
        self.assertIn(f"spend: {spend.line(c)}", err.getvalue())


class Allowance(unittest.TestCase):
    """What one call may spend: its step budget, lowered to what the caps leave; nothing left = stop."""

    def test_under_the_cap_the_step_budget_stands(self):
        self.assertEqual(spend.allowance(3, 5.0, 20), {"budget": 3, "stop": None})
        self.assertEqual(spend.allowance(3, 500.0, None), {"budget": 3, "stop": None})

    def test_near_the_cap_the_budget_is_lowered_to_what_is_left(self):
        self.assertEqual(spend.allowance(3, 18.756, 20), {"budget": 1.24, "stop": None})

    def test_nothing_left_stops_with_the_cap_and_the_total(self):
        self.assertEqual(spend.allowance(3, 20.004, 20)["stop"], {"cap": "ticket_max", "spent": 20.004, "max": 20})
        self.assertEqual(spend.allowance(3, 19.995, 20)["stop"]["cap"], "ticket_max")  # under a cent left

    def test_the_run_cap_counts_too_and_the_tighter_one_wins(self):
        self.assertEqual(spend.allowance(3, 1.0, 20, run_spent=49.0, run_max=50), {"budget": 1.0, "stop": None})
        self.assertEqual(spend.allowance(3, 1.0, 20, run_spent=50.0, run_max=50)["stop"],
                         {"cap": "run_max", "spent": 50.0, "max": 50})
        self.assertEqual(spend.allowance(3, 20.0, 20, run_spent=50.0, run_max=50)["stop"]["cap"], "ticket_max")

    def test_text_names_the_total_and_the_cap(self):
        self.assertEqual(spend.cap_text({"cap": "ticket_max", "spent": 20.004, "max": 20}),
                         "spend cap reached: $20.00 spent of budget_usd.ticket_max $20.00")


class Turns(unittest.TestCase):
    def test_max_turns_by_step_kind_then_group(self):
        cfg = config(limits={"max_turns": {"implement": 60, "fix": 30, "fix-ci": 10}})
        self.assertEqual(spend.turns(cfg, "implement"), 60)
        self.assertEqual(spend.turns(cfg, "fix-gates:2"), 30)
        self.assertEqual(spend.turns(cfg, "fix-ci:1"), 10)
        self.assertIsNone(spend.turns(cfg, "review"))
        self.assertIsNone(spend.turns(config(), "implement"))

    def test_command_passes_max_turns_only_when_set(self):
        cmd = llm.command(model="sonnet", budget=1.24, max_turns=30)
        self.assertEqual(cmd[cmd.index("--max-turns") + 1], "30")
        self.assertEqual(cmd[cmd.index("--max-budget-usd") + 1], "1.24")
        self.assertNotIn("--max-turns", llm.command(model="sonnet"))


class Recorder:
    """A fake claude: records each call's kwargs and appends a cost row like llm.claude does."""

    def __init__(self, usd=1.0, ts=1):
        self.calls, self.usd, self.ts = [], usd, ts

    def __call__(self, text, *, cwd, step, cost_log=None, **kw):
        self.calls.append({"step": step, **kw})
        Path(cost_log).parent.mkdir(parents=True, exist_ok=True)
        with open(cost_log, "a") as f:
            f.write(json.dumps({"ts": self.ts, "step": step, "usd": self.usd}) + "\n")
        return {"criteria": [], "findings": [], "lessons": []}, "sid"


def spent(cfg, n, *usd):
    run = Run(cfg, n)
    run.dir.mkdir(parents=True, exist_ok=True)
    with run.cost_log.open("a") as f:
        for u in usd:
            f.write(json.dumps({"ts": 1, "step": "implement", "usd": u}) + "\n")
    return run


class Choke(unittest.TestCase):
    """Loop._llm: every LLM call of the loop goes through it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = {**config(), "_root": self.tmp.name}
        self.claude = Recorder()
        self.lp = Loop(self.cfg, claude=self.claude, tracker=NoIssues(), environ={"PATH": "/bin"})

    def test_a_call_under_the_cap_gets_its_step_budget_and_its_cost_row_is_kept(self):
        run = spent(self.cfg, 7, 5.0)
        self.lp._llm(run, "x", cwd=".", step="review", budget_key="review")
        self.assertEqual(self.claude.calls[0]["budget"], 3)
        self.assertIsNone(self.claude.calls[0]["max_turns"])
        self.assertEqual(spend.ticket_spent(run.cost_log), 6.0)

    def test_near_the_ticket_cap_the_budget_is_lowered(self):
        run = spent(self.cfg, 7, 10.0, 9.5)
        self.lp._llm(run, "x", cwd=".", step="fix-gates:1", budget_key="fix")
        self.assertEqual(self.claude.calls[0]["budget"], 0.5)

    def test_at_the_ticket_cap_no_call_is_made(self):
        run = spent(self.cfg, 7, 12.0, 8.0)
        with self.assertRaises(spend.CapReached) as e:
            self.lp._llm(run, "x", cwd=".", step="review", budget_key="review")
        self.assertEqual(self.claude.calls, [])
        self.assertEqual(str(e.exception), "spend cap reached: $20.00 spent of budget_usd.ticket_max $20.00")
        self.assertIsInstance(e.exception, RuntimeError)
        self.assertNotIsInstance(e.exception, llm.LLMError)  # no fresh-session retry

    def test_max_turns_is_passed_for_the_step(self):
        self.cfg["limits"] = {"max_turns": {"review": 12}}
        self.lp._llm(spent(self.cfg, 7), "x", cwd=".", step="review", budget_key="review")
        self.assertEqual(self.claude.calls[0]["max_turns"], 12)


def rows(cfg, n, *ts_usd):
    run = Run(cfg, n)
    run.dir.mkdir(parents=True, exist_ok=True)
    with run.cost_log.open("a") as f:
        for ts, usd in ts_usd:
            f.write(json.dumps({"ts": ts, "step": "implement", "usd": usd}) + "\n")
    return run


class RunCap(unittest.TestCase):
    """budget_usd.run_max: every ticket's cost log since the run started, parallel children included."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = {**config(budget_usd={"run_max": 30}), "_root": self.tmp.name}

    def test_run_spent_sums_every_ticket_since_the_start(self):
        rows(self.cfg, 3, (100, 5.0), (200, 4.0))
        rows(self.cfg, 12, (150, 1.0), (300, 2.5))
        (runs_dir(self.cfg) / "kb-cost.jsonl").write_text(json.dumps({"ts": 300, "usd": 9.0}) + "\n")
        self.assertEqual(spend.run_spent(runs_dir(self.cfg), 150), 7.5)
        self.assertEqual(spend.run_spent(runs_dir(self.cfg) / "missing", 0), 0)

    def test_a_call_gets_at_most_what_the_run_leaves(self):
        rows(self.cfg, 3, (100, 29.0))
        run = rows(self.cfg, 4, (200, 0.5))
        claude = Recorder(ts=300)
        lp = Loop(self.cfg, claude=claude, tracker=NoIssues(), environ={"PATH": "/bin"})
        lp.run_start = 50
        lp._llm(run, "x", cwd=".", step="review", budget_key="review")
        self.assertEqual(claude.calls[0]["budget"], 0.5)
        with self.assertRaises(spend.CapReached) as e:
            lp._llm(run, "x", cwd=".", step="review", budget_key="review")
        self.assertEqual(str(e.exception), "spend cap reached: $30.50 spent of budget_usd.run_max $30.00")
        lp.run_start = 350  # a later run: the earlier spend does not count
        lp._llm(run, "x", cwd=".", step="review", budget_key="review")

    def test_a_run_at_its_cap_stops_before_picking_a_ticket(self):
        rows(self.cfg, 3, (100, 31.0))

        class Untouched(NoIssues):
            def issues(self, refresh=False):
                raise AssertionError("the tracker is not asked once the run cap is reached")
        err = io.StringIO()
        with mock.patch.dict(os.environ, {spend.RUN_START_ENV: "50"}), redirect_stderr(err):
            code = Loop(self.cfg, claude=None, tracker=Untouched(), environ={"PATH": "/bin"}).run()
        self.assertEqual(code, 2)
        self.assertIn("run stopped: spend cap reached: $31.00 spent of budget_usd.run_max $30.00", err.getvalue())

    def test_parallel_children_get_the_parents_start(self):
        lp = Loop(self.cfg, claude=None, tracker=NoIssues(), environ={"PATH": "/bin"})
        lp.run_start = 1234
        self.assertEqual(lp._child_env(), {spend.RUN_START_ENV: "1234"})


class FixRounds(unittest.TestCase):
    """Gate-fix rounds and escalation counted per ticket, not per pass."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = {**config(gates=[{"name": "g", "cmd": "exit 1"}], loop={"max_fix_rounds": 2, "max_fix_rounds_ticket": 3},
                             models={"escalate": "opus"}), "_root": self.tmp.name}
        self.calls = []

    def claude(self, text, *, cwd, step, model=None, **kw):
        self.calls.append((step, model))
        return {"summary": "s", "pr_sections": [], "lessons": [], "concerns": []}, "sid"

    def test_rounds_and_escalation_carry_over_passes(self):
        lp = Loop(self.cfg, claude=self.claude, tracker=NoIssues(), environ={"PATH": "/usr/bin:/bin"})
        run = Run(self.cfg, 7)
        run.set(key="#7", session="sid")
        for _ in range(3):  # e.g. the first pass, then a review round, then a follow-up fix
            lp._gate_rounds(run, self.tmp.name, "#7")
        self.assertEqual(self.calls, [("fix-gates:1", "sonnet"), ("fix-gates:2", "opus"), ("fix-gates:1", "sonnet")])
        self.assertEqual(run["fix_rounds"], 3)
        self.assertEqual(len(run["escalations"]), 1)
        self.assertEqual(lp._fix_rounds_note(run), "; this ticket's gate-fix rounds are used up (loop.max_fix_rounds_ticket: 3)")

    def test_the_ticket_limit_makes_the_last_round_of_a_pass_and_escalates_there(self):
        self.cfg["loop"]["max_fix_rounds_ticket"] = 1
        lp = Loop(self.cfg, claude=self.claude, tracker=NoIssues(), environ={"PATH": "/usr/bin:/bin"})
        run = Run(self.cfg, 7)
        run.set(key="#7", session="sid")
        lp._gate_rounds(run, self.tmp.name, "#7")
        self.assertEqual(self.calls, [("fix-gates:1", "opus")])

    def test_under_the_ticket_limit_there_is_no_note(self):
        lp = Loop(self.cfg, claude=self.claude, tracker=NoIssues())
        run = Run(self.cfg, 7)
        run.set(fix_rounds=1)
        self.assertEqual(lp._fix_rounds_note(run), "")


class TicketFlow(unittest.TestCase):
    """do_ticket on a repo with a bare origin; fake claude that records cost rows, _ship stubbed."""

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
        (self.repo / "app.py").write_text("x = 0\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "seed")
        git(self.repo, "push", "-q", "origin", "main")
        self.cfg = config(_root=str(self.repo), _configured=True, gates=[{"name": "check", "cmd": "exit 0"}],
                          workspace={"dir": str(root / "wt")}, loop={"refine": "off"})
        self.calls, self.shipped, self.usd = [], [], {"implement": 20.0}

    def claude(self, text, *, cwd, step, cost_log=None, **kw):
        self.calls.append(step)
        with open(cost_log, "a") as f:
            f.write(json.dumps({"ts": 1, "step": step, "usd": self.usd.get(step.split(":")[0], 0.1)}) + "\n")
        if step == "implement":
            (Path(cwd) / "app.py").write_text("x = 1\n")
            return {"summary": "s", "pr_sections": [], "lessons": [], "concerns": []}, "sid1"
        return {"criteria": [], "findings": [], "lessons": []}, "sid2"

    def run_ticket(self):
        issue = {"number": 7, "title": "Ticket 7", "body": "Do x.", "labels": ["in-progress"], "state": "OPEN"}
        tracker = type("T", (FakeTrackerBase,), {"get": lambda self, n: issue, "set_status": lambda self, *a: None})()
        lp = Loop(self.cfg, claude=self.claude, tracker=tracker, environ={"PATH": "/usr/bin:/bin"})
        lp._ship = lambda run, ws, issue, impl, failure: self.shipped.append(failure) or True
        lp.do_ticket({**issue, "key": "#7", "blocked_by": []})
        return Run(self.cfg, 7)

    def test_a_ticket_at_its_cap_stops_before_the_next_call_with_the_total_in_the_pr(self):
        run = self.run_ticket()
        self.assertEqual(self.calls, ["implement"])  # no review call
        [failure] = self.shipped
        self.assertEqual(failure["reason"], "spend cap reached: $20.00 spent of budget_usd.ticket_max $20.00")
        cap = run["cap"]
        self.assertEqual({k: cap[k] for k in ("cap", "spent", "max", "step")},
                         {"cap": "ticket_max", "spent": 20.0, "max": 20, "step": "review"})
        self.assertIn("ts", cap)

    def test_under_the_cap_the_ticket_ships_as_before(self):
        self.usd["implement"] = 1.0
        self.run_ticket()
        self.assertEqual(self.shipped, [None])
        self.assertEqual(self.calls, ["implement", "review"])


class KbSummaries(unittest.TestCase):
    def test_summaries_stop_at_the_cap_and_the_kb_update_goes_on(self):
        with tempfile.TemporaryDirectory() as d:
            git(d, "init", "-q")
            (Path(d) / "a.py").write_text("x = 1\n")
            (Path(d) / "b.py").write_text("y = 2\n")
            git(d, "add", "-A")
            cfg = {**config(kb={"batch_chars": 10}), "_root": d}
            asked = []

            def capped(text, **kw):
                asked.append(kw["step"])
                raise spend.CapReached({"cap": "ticket_max", "spent": 20.0, "max": 20})
            err = io.StringIO()
            with redirect_stderr(err):
                got = kb.update(cfg, d, claude=capped)
        self.assertEqual((got["files"], got["llm"]), (2, 0))
        self.assertEqual(asked, ["summarize"])  # no batch after the cap
        self.assertIn("summaries stopped: spend cap reached", err.getvalue())


class Shown(unittest.TestCase):
    """`agent-kit log`, `report` and `status` show spend against the caps."""

    def test_log_lines_give_spend_rounds_cap_and_override(self):
        cfg = config()
        state = {"fix_rounds": 6, "cap": {"cap": "ticket_max", "spent": 20.01, "max": 20, "step": "review", "ts": 5}}
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "cost.jsonl"
            log.write_text(json.dumps({"ts": 1, "usd": 12.0}) + "\n" + json.dumps({"ts": 2, "usd": 8.01}) + "\n")
            self.assertEqual(report.spend_lines(state, log, cfg), [
                "## spend",
                "$20.01 of budget_usd.ticket_max $20.00 (100%); gate-fix rounds 6 of loop.max_fix_rounds_ticket 6",
                "review: spend cap reached: $20.01 spent of budget_usd.ticket_max $20.00"])
            over = {"fix_rounds": 6, "overrides": [{"ts": 2, "fix_rounds": 6}]}  # the override cleared the cap
            self.assertEqual(report.spend_lines(over, log, cfg)[1:], [
                "$8.01 of budget_usd.ticket_max $20.00 (40%) since your override; gate-fix rounds 0 of "
                "loop.max_fix_rounds_ticket 6"])
            self.assertEqual(spend.against_cap(state, log, cfg, 20.01), "$20.01/$20.00")
            self.assertEqual(spend.against_cap(over, log, cfg, 20.01), "$20.01 ($8.01/$20.00 since your override)")
            self.assertEqual(spend.against_cap(state, log, config(budget_usd={"ticket_max": None}), 20.01), "$20.01")
        self.assertEqual(report.spend_lines({}, Path("missing.jsonl"), config(budget_usd={"ticket_max": None}))[1],
                         "$0.00, no budget_usd.ticket_max; gate-fix rounds 0 of loop.max_fix_rounds_ticket 6")

    def test_report_counts_capped_tickets_and_names_the_caps(self):
        with tempfile.TemporaryDirectory() as d:
            for n, usd, cap in ((3, 20.0, {"cap": "ticket_max", "ts": 1}), (4, 2.5, None)):
                (Path(d) / str(n)).mkdir()
                (Path(d) / str(n) / "cost.jsonl").write_text(json.dumps({"ts": 1, "step": "implement", "usd": usd}) + "\n")
                (Path(d) / str(n) / "state.json").write_text(json.dumps({"cap": cap} if cap else {}))
            rep = report.collect(d)
        self.assertEqual([r["capped"] for r in rep["rows"]], [1, 0])
        self.assertEqual(rep["total"]["capped"], 1)
        self.assertIn("capped", report.render(rep).splitlines()[0])
        self.assertEqual(report.caps_line(rep, config()),
                         "caps: ticket_max $20.00 (highest #3 $20.00), run_max none; 1 ticket stopped by a cap")


if __name__ == "__main__":
    unittest.main()
