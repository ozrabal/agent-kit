import copy
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentkit import report, scope  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402
from agentkit.loop import Loop, Run, undone_reason  # noqa: E402
from fake_tracker import FakeTrackerBase  # noqa: E402


def ok(spec, key, number=1):
    return scope.matches(scope.parse(spec), key, number)


class ParseMatch(unittest.TestCase):
    def test_list_of_keys(self):
        self.assertTrue(ok("E18-01,E18-03", "E18-03"))
        self.assertFalse(ok("E18-01,E18-03", "E18-02"))

    def test_key_match_ignores_case_and_leading_zeros(self):
        self.assertTrue(ok("e18-1", "E18-01"))

    def test_issue_number(self):
        self.assertTrue(ok("#42", "#42", 42))
        self.assertTrue(ok("#42", "E1-07", 42))  # a keyed issue is still its number
        self.assertFalse(ok("#42", "#43", 43))

    def test_range_inclusive(self):
        spec = "E18-01..E18-04"
        self.assertTrue(ok(spec, "E18-01"))
        self.assertTrue(ok(spec, "E18-04"))
        self.assertFalse(ok(spec, "E18-05"))
        self.assertFalse(ok(spec, "E17-02"))
        self.assertFalse(ok(spec, "#3", 3))

    def test_range_suffix_falls_inside_its_number(self):
        self.assertTrue(ok("E18-01..E18-04", "E18-02a"))
        self.assertTrue(ok("E18-01..E18-04", "E18-04b"))

    def test_glob(self):
        self.assertTrue(ok("E18-*", "E18-12"))
        self.assertFalse(ok("E18-*", "E19-01"))
        self.assertTrue(ok("e18-*", "E18-12"))

    def test_combined_with_spaces(self):
        terms = scope.parse(" E18-01..E18-02 , #9, X-* ")
        self.assertTrue(scope.matches(terms, "E18-02", 5))
        self.assertTrue(scope.matches(terms, "#9", 9))
        self.assertTrue(scope.matches(terms, "X-3", 7))
        self.assertFalse(scope.matches(terms, "E18-03", 8))

    def test_malformed(self):
        for bad in (5, "", " , ", "E18-04..E18-01", "E18-01..E19-04", "#x", "E18-01..", "a..b..c"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as cm:
                    scope.parse(bad)
                self.assertTrue(str(cm.exception))



LABELS = DEFAULTS["tracker"]["labels"]


class Why(unittest.TestCase):
    def why(self, labels=("ready-for-agent",), done=False, unmet=(), run=None, refine=()):
        return undone_reason(list(labels), LABELS, done=done, unmet=list(unmet), run_status=run,
                             refine_reasons=list(refine))

    def test_reasons(self):
        self.assertIsNone(self.why(done=True))
        self.assertEqual(self.why(run="pr_open"), "PR open, not merged yet")
        self.assertEqual(self.why(run="needs_human", labels=["needs-human"]), "needs a human")
        self.assertEqual(self.why(run="questions"), "waiting for your answers")
        self.assertEqual(self.why(run="abandoned"), "run status abandoned")
        self.assertEqual(self.why(labels=["needs-human"]), "labelled needs-human")
        self.assertEqual(self.why(labels=["needs-refinement"]), "labelled needs-refinement")
        self.assertEqual(self.why(labels=["in-progress"]), "labelled in-progress")
        self.assertEqual(self.why(labels=["bug"]), "not labelled ready-for-agent")
        self.assertEqual(self.why(unmet=[7, 9]), "blocked by #7, #9")
        self.assertEqual(self.why(refine=["no criteria"]), "not ready: no criteria")
        self.assertEqual(self.why(), "ready")


BODY = "## Acceptance criteria\n\n- works\n"


class KeyTracker(FakeTrackerBase):
    """Issues titled '<key> ...'; ready unless given labels; blockers as {number: [numbers]}."""

    def __init__(self, keys, labels=None, blockers=None, closed=()):
        self.iss = {n: {"number": n, "title": f"{k} ticket", "body": BODY, "state": "CLOSED" if n in closed else "OPEN",
                        "labels": (labels or {}).get(n, ["ready-for-agent"])} for n, k in keys.items()}
        self.bl = blockers or {}

    def issues(self, refresh=False):
        return self.iss

    def get(self, n):
        return self.iss[n]

    def key(self, i):
        return i["title"].split()[0]

    def blockers(self, i):
        return self.bl.get(i["number"], [])

    def is_done(self, i):
        return i["state"] == "CLOSED"

    def set_status(self, n, old, new):
        self.iss[n]["labels"] = [new]

    def close(self, n, reason="completed"):
        self.iss[n]["state"] = "CLOSED"

    def pr_state(self, ref):
        return {"state": "MERGED" if ref in self.merged else "OPEN"}

    merged = set()

    def candidates(self):
        res = []
        for n, i in sorted(self.iss.items()):
            if i["state"] == "OPEN" and "ready-for-agent" in i["labels"]:
                unmet = [b for b in self.blockers(i) if not self.is_done(self.iss[b])]
                res.append({**i, "key": self.key(i), "blocked_by": self.blockers(i), "unmet": unmet})
        return res


KEYS = {10: "E17-09", 11: "E18-01", 12: "E18-02", 13: "E18-03", 14: "E18-05"}


class LoopScope(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg["guard"]["required"] = False  # the guard-hooks refusal has its own tests (test_failure_states.GuardHooksRequired)
        self.cfg.update(_root=self.tmp.name, _configured=True)

    def loop(self, tr, keys=None):
        return Loop(self.cfg, claude=None, tracker=tr, keys=keys)

    def test_pick_takes_the_lowest_ticket_in_scope(self):
        self.assertEqual(self.loop(KeyTracker(KEYS), "E18-02..E18-04").pick(dry=True)["number"], 12)

    def test_pick_without_scope_takes_any(self):
        self.assertEqual(self.loop(KeyTracker(KEYS)).pick(dry=True)["number"], 10)

    def test_config_scope_and_flag_overrides_it(self):
        self.cfg["loop"]["scope"] = "E18-03"
        self.assertEqual(self.loop(KeyTracker(KEYS)).pick(dry=True)["number"], 13)
        self.assertEqual(self.loop(KeyTracker(KEYS), "E18-05").pick(dry=True)["number"], 14)

    def test_out_of_scope_blocker_keeps_the_ticket_waiting(self):
        lp = self.loop(KeyTracker(KEYS, blockers={11: [10]}), "E18-01")
        self.assertIsNone(lp.pick(dry=True))

    def test_status_lists_only_scope_and_names_it(self):
        lines = self.loop(KeyTracker(KEYS), "E18-01..E18-02").status_lines()
        self.assertEqual(lines[0], "SCOPE   E18-01..E18-02")
        tickets = [l for l in lines if l.startswith("READY")]
        self.assertEqual(tickets, ["READY   #11 E18-01 ticket", "READY   #12 E18-02 ticket"])

    def test_bad_scope_is_an_error(self):
        with self.assertRaises(ValueError):
            self.loop(KeyTracker(KEYS), "E18-04..E18-01")
        with self.assertRaises(ValueError):
            self.loop(KeyTracker(KEYS), "")



class RunScope(unittest.TestCase):
    """Loop.run with a scope. do_ticket opens a PR (state only); a poll merges every open PR unless `stuck`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg["guard"]["required"] = False  # the guard-hooks refusal has its own tests (test_failure_states.GuardHooksRequired)
        self.cfg.update(_root=self.tmp.name, _configured=True)
        self.cfg["merge"]["poll_seconds"] = 0
        self.cfg["loop"]["refine"] = "off"
        self.done, self.polls, self.stuck = [], 0, set()

    def open_pr(self, n, key):
        Run(self.cfg, n).set(number=n, key=key, status="pr_open", pr=f"pr/{n}", branch=f"b{n}")

    def loop(self, tr, keys):
        lp = Loop(self.cfg, claude=None, tracker=tr, keys=keys)

        def do_ticket(issue, dry=False):
            self.done.append(issue["number"])
            tr.set_status(issue["number"], "ready", "in-progress")
            self.open_pr(issue["number"], issue["key"])
            return True

        def follow_up():
            self.polls += 1
            if self.polls > 20:
                raise AssertionError("still polling")
            tr.merged = {f"pr/{r.s['number']}" for r in map(lambda n: Run(self.cfg, n), tr.iss)
                         if r["pr"] and r["number"] not in self.stuck}
            return False

        lp.do_ticket, lp.follow_up = do_ticket, follow_up
        return lp

    def test_without_wait_does_the_scope_then_stops(self):
        lp = self.loop(KeyTracker(KEYS), "E18-01..E18-02")
        self.cfg["merge"]["max_open_prs"] = 5
        self.assertEqual(lp.run(), 0)
        self.assertEqual(self.done, [11, 12])

    def test_wait_follows_in_scope_prs_until_the_scope_is_merged(self):
        tr = KeyTracker(KEYS, blockers={12: [11]})
        self.cfg["merge"]["max_open_prs"] = 2  # a free slot, but #12 waits on #11's merge
        self.assertEqual(self.loop(tr, "E18-01..E18-02").run(wait=True), 0)
        self.assertEqual(self.done, [11, 12])
        self.assertEqual({tr.iss[n]["state"] for n in (11, 12)}, {"CLOSED"})

    def test_wait_stops_when_the_scope_is_done_despite_other_open_prs(self):
        tr = KeyTracker(KEYS, closed=(13,))
        self.open_pr(10, "E17-09")
        self.stuck.add(10)
        self.assertEqual(self.loop(tr, "E18-03").run(wait=True), 0)
        self.assertEqual((self.done, self.polls), ([], 0))

    def test_out_of_scope_pr_in_the_only_slot_is_polled_until_it_merges(self):
        tr = KeyTracker(KEYS)
        self.open_pr(10, "E17-09")
        self.assertEqual(self.loop(tr, "E18-05").run(wait=True), 0)
        self.assertEqual(self.done, [14])
        self.assertGreater(self.polls, 0)


    def test_stopping_lists_what_the_scope_left_undone(self):
        tr = KeyTracker({**KEYS, 15: "E18-04", 16: "E18-06"}, labels={13: ["bug"], 15: ["needs-refinement"]},
                        blockers={12: [10]}, closed=(14,))
        self.cfg["merge"]["max_open_prs"] = 5
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(self.loop(tr, "E18-*").run(), 0)
        self.assertEqual(self.done, [11, 16])
        self.assertIn("scope E18-*: not done:\n"
                      "[agent-kit]   #11 E18-01 ticket: PR open, not merged yet\n"
                      "[agent-kit]   #12 E18-02 ticket: blocked by #10\n"
                      "[agent-kit]   #13 E18-03 ticket: not labelled ready-for-agent\n"
                      "[agent-kit]   #15 E18-04 ticket: labelled needs-refinement\n"
                      "[agent-kit]   #16 E18-06 ticket: PR open, not merged yet\n", err.getvalue())


    def test_wait_does_not_wait_on_a_needs_human_ticket(self):
        tr = KeyTracker(KEYS, labels={11: ["needs-human"]})
        Run(self.cfg, 11).set(number=11, key="E18-01", status="needs_human", pr="pr/11", branch="b11")
        self.stuck.add(11)
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(self.loop(tr, "E18-01").run(wait=True), 0)
        self.assertEqual(self.polls, 0)
        self.assertIn("#11 E18-01 ticket: needs a human", err.getvalue())

    def test_parallel_wait_follows_in_scope_prs_too(self):
        self.cfg["loop"]["parallel"], self.cfg["merge"]["max_open_prs"] = 2, 3
        tr = KeyTracker(KEYS, labels={11: ["in-progress"]}, blockers={12: [11]})
        self.open_pr(11, "E18-01")
        self.assertEqual(self.loop(tr, "E18-01..E18-02").run(wait=True), 0)
        self.assertEqual(self.done, [12])
        self.assertEqual(tr.iss[12]["state"], "CLOSED")

    def test_status_lists_only_runs_in_scope(self):
        self.open_pr(10, "E17-09")
        self.open_pr(11, "E18-01")
        runs = [l.split(" status=")[0] for l in self.loop(KeyTracker(KEYS), "E18-*").status_lines() if l.startswith("RUN")]
        self.assertEqual(runs, ["RUN     #11 E18-01"])

    def test_the_scope_is_recorded_on_each_run(self):
        self.cfg["merge"]["max_open_prs"] = 5
        self.loop(KeyTracker(KEYS), "E18-01").run()
        state = Run(self.cfg, 11).s
        self.assertEqual(state["scope"], "E18-01")
        self.assertEqual(report.run_lines(state)[:2], ["## scope", "E18-01"])
        self.assertIsNone(Run(self.cfg, 12)["scope"])


if __name__ == "__main__":
    unittest.main()
