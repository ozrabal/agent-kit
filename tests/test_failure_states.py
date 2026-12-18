"""#46: clean failure states, a read-only status and a resilient --wait loop."""
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import followup, hooks, report, util  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402
from agentkit.loop import Loop, Run  # noqa: E402
from fake_tracker import FakeTrackerBase  # noqa: E402


class AtomicWrite(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.f = self.d / "state.json"

    def test_writes_json(self):
        util.write_json(self.f, {"a": 1})
        self.assertEqual(json.loads(self.f.read_text()), {"a": 1})

    def test_crash_mid_write_keeps_old_file_and_leaves_no_temp(self):
        util.write_json(self.f, {"status": "pr_open"})
        with mock.patch.object(util.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                util.write_json(self.f, {"status": "done"})
        self.assertEqual(json.loads(self.f.read_text()), {"status": "pr_open"})
        self.assertEqual([p.name for p in self.d.iterdir()], ["state.json"])

    def test_unserializable_data_keeps_old_file(self):
        util.write_json(self.f, {"status": "pr_open"})
        with self.assertRaises(TypeError):
            util.write_json(self.f, {"x": object()})
        self.assertEqual(json.loads(self.f.read_text()), {"status": "pr_open"})
        self.assertEqual([p.name for p in self.d.iterdir()], ["state.json"])


def config(**over):
    cfg = copy.deepcopy(DEFAULTS)
    for k, v in over.items():
        cfg[k] = {**cfg[k], **v} if isinstance(v, dict) and isinstance(cfg.get(k), dict) else v
    return cfg


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


class Tracker(FakeTrackerBase):
    """Records label moves and comments; `broken` names methods that raise like a failing gh call."""

    def __init__(self, labels=("in-progress",), state="OPEN"):
        self.issue = {"number": 7, "title": "Ticket 7", "body": "Do x.", "labels": list(labels), "state": state}
        self.calls, self.broken, self.prs = [], set(), {}

    def _do(self, name, *args):
        self.calls.append((name, *args))
        if name in self.broken:
            raise RuntimeError(f"command failed (1): gh {name}: HTTP 502")

    def get(self, n):
        return self.issue

    def set_status(self, n, old, new):
        self._do("set_status", n, old, new)
        names = DEFAULTS["tracker"]["labels"]
        self.issue["labels"] = [l for l in self.issue["labels"] if not old or l != names[old]] + [names[new]]

    def remove_label(self, n, status):
        self._do("remove_label", n, status)
        self.issue["labels"] = [l for l in self.issue["labels"] if l != DEFAULTS["tracker"]["labels"][status]]

    def issue_comment(self, n, body):
        self._do("issue_comment", n, body)

    def close(self, n, reason="completed"):
        self._do("close", n)

    def pr_state(self, ref):
        return self.prs.get(ref)

    def find_pr(self, branch):
        return None

    def candidates(self):
        return []

    def key(self, i):
        return f"#{i['number']}"

    def blockers(self, i):
        return []

    untrusted_why = None

    def untrusted(self, i):
        return self.untrusted_why

    def comment_of(self, n=7):
        return next(c[2] for c in self.calls if c[0] == "issue_comment" and c[1] == n)


class Repo(unittest.TestCase):
    """A repo with a bare origin; a fake claude that writes (or not) a change."""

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
                          workspace={"dir": str(root / "wt")}, loop={"refine": "off"},
                          guard={"required": False})  # the guard-hooks refusal has its own tests (test_failure_states.GuardHooksRequired)
        self.change = False
        self.tr = Tracker()

    def claude(self, text, *, cwd, step, cost_log=None, **kw):
        if self.change and step == "implement":
            (Path(cwd) / "app.py").write_text("x = 1\n")
        if step.startswith("review"):
            return {"criteria": [], "findings": [], "lessons": []}, "sid2"
        return {"summary": "s", "pr_sections": [], "lessons": [], "concerns": []}, "sid1"

    def loop(self):
        return Loop(self.cfg, claude=self.claude, tracker=self.tr, environ={"PATH": "/usr/bin:/bin"})

    def run_ticket(self, lp=None):
        lp = lp or self.loop()
        with redirect_stderr(io.StringIO()) as err:
            ok = lp.do_ticket({**self.tr.issue, "key": "#7", "blocked_by": []})
        self.log = err.getvalue()
        return ok, Run(self.cfg, 7)


class FailedRun(Repo):
    def test_no_change_ends_needs_human_with_a_reason_comment(self):
        ok, run = self.run_ticket()
        self.assertFalse(ok)
        self.assertEqual(run["status"], "failed")
        self.assertIn(("set_status", 7, "wip", "needs_human"), self.tr.calls)
        self.assertEqual(self.tr.issue["labels"], ["needs-human"])
        body = self.tr.comment_of()
        self.assertIn("implementer produced no changes", body)
        self.assertIn(".agent/runs/7", body)
        self.assertIn(followup.MARKER, body)
        self.assertTrue(run["failure_reported"]["ts"])

    def test_a_tracker_error_leaves_it_unreported_and_the_run_still_ends(self):
        self.tr.broken.add("set_status")
        ok, run = self.run_ticket()
        self.assertFalse(ok)
        self.assertEqual(run["status"], "failed")
        self.assertIsNone(run["failure_reported"])
        self.assertIn("could not report the failure", self.log)

    def test_starting_again_clears_needs_human(self):
        self.run_ticket()
        self.tr.issue["labels"] = ["needs-human", "ready-for-agent"]
        self.change = True
        lp = self.loop()
        lp._ship = lambda *a: True
        self.run_ticket(lp)
        self.assertEqual(sorted(self.tr.issue["labels"]), ["in-progress"])


class DraftPr(Repo):
    def test_a_failure_with_a_draft_pr_swaps_the_label_too(self):
        self.change = True
        lp = self.loop()
        run = Run(self.cfg, 7)
        lp.tr.find_pr = lambda b: None
        lp.tr.create_pr = lambda *a, **k: "https://github.com/o/r/pull/9"
        ws = lp.workspace(run, {**self.tr.issue, "key": "#7"})
        (ws / "app.py").write_text("x = 2\n")
        with redirect_stderr(io.StringIO()):
            lp._ship(run, ws, {**self.tr.issue, "key": "#7"}, {"summary": "s"}, {"reason": "gates fail", "ts": 1})
        self.assertEqual(Run(self.cfg, 7)["status"], "needs_human")
        self.assertIn(("set_status", 7, "wip", "needs_human"), self.tr.calls)


class Sweep(unittest.TestCase):
    """reconcile reports failed runs that were not reported (old runs, or a tracker error at the time)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = config(_root=self.tmp.name)

    def failed(self, **state):
        Run(self.cfg, 7).set(key="#7", title="t", status="failed", failure={"reason": "worktree setup failed", "ts": 1},
                             **state)

    def reconcile(self, tr):
        with redirect_stderr(io.StringIO()):
            Loop(self.cfg, tracker=tr).reconcile()

    def test_an_unreported_failed_run_is_labelled_and_commented(self):
        self.failed()
        tr = Tracker()
        self.reconcile(tr)
        self.assertEqual(tr.issue["labels"], ["needs-human"])
        self.assertIn("worktree setup failed", tr.comment_of())
        self.assertTrue(Run(self.cfg, 7)["failure_reported"]["ts"])

    def test_a_reported_one_is_left_alone(self):
        self.failed(failure_reported={"ts": 2})
        tr = Tracker()
        self.reconcile(tr)
        self.assertEqual(tr.calls, [])

    def test_a_closed_or_not_in_progress_issue_is_marked_skipped_without_writes(self):
        for labels, state in ((["in-progress"], "CLOSED"), (["done"], "OPEN")):
            self.failed(failure_reported=None)
            tr = Tracker(labels, state)
            self.reconcile(tr)
            self.assertEqual(tr.calls, [])
            self.assertTrue(Run(self.cfg, 7)["failure_reported"]["skipped"])


class Shown(unittest.TestCase):
    def test_status_says_why_it_failed_and_that_it_was_reported(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = config(_root=d)
            Run(cfg, 7).set(key="#7", status="failed", failure={"reason": "implementer produced no changes"},
                            failure_reported={"ts": 1})
            [line] = Loop(cfg, tracker=Tracker()).status_lines()
        self.assertIn("status=failed", line)
        self.assertIn("failed: implementer produced no changes; labelled needs-human", line)

    def test_log_shows_the_failure_and_whether_it_was_reported(self):
        lines = report.run_lines({"status": "failed", "failure": {"reason": "implementer produced no changes"},
                                  "failure_reported": {"ts": 1}})
        self.assertIn("## failure", lines)
        self.assertIn("implementer produced no changes", "\n".join(lines))
        self.assertIn("labelled needs-human", "\n".join(lines))
        lines = report.run_lines({"status": "failed", "failure": {"reason": "x"}})
        self.assertIn("not reported yet", "\n".join(lines))


class Abandoned(unittest.TestCase):
    """A PR closed without merge: in-progress removed, worktree and local branch removed, status abandoned."""
    PR = "https://github.com/o/r/pull/5"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = config(_root=self.tmp.name)
        Run(self.cfg, 7).set(key="#7", title="t", status="pr_open", pr=self.PR, branch="agent/7-x", ws="/nowhere")
        self.tr = Tracker()
        self.tr.prs[self.PR] = {"state": "CLOSED"}
        self.cleaned = []

    def reconcile(self):
        lp = Loop(self.cfg, tracker=self.tr)
        lp._cleanup = self.cleaned.append
        with redirect_stderr(io.StringIO()):
            lp.reconcile()

    def test_closed_pr_clears_in_progress_and_the_workspace(self):
        self.reconcile()
        run = Run(self.cfg, 7)
        self.assertEqual(run["status"], "abandoned")
        self.assertEqual(self.tr.calls, [("remove_label", 7, "wip"), ("remove_label", 7, "needs_human")])
        self.assertEqual(self.tr.issue["labels"], [])
        self.assertEqual([r["number"] for r in self.cleaned], [7])
        self.assertEqual(run["abandoned"]["pr"], self.PR)

    def test_a_tracker_error_keeps_the_run_for_the_next_reconcile(self):
        self.tr.broken.add("remove_label")
        self.reconcile()  # logged, not raised
        self.assertEqual(Run(self.cfg, 7)["status"], "pr_open")
        self.assertEqual(self.cleaned, [])


class PickedAgain(Repo):
    """You set ready again on an abandoned ticket: it starts fresh (new branch, new session, fresh allowance)."""

    def abandon(self):
        Run(self.cfg, 7).set(key="#7", title="t", status="abandoned", pr="https://github.com/o/r/pull/5",
                             branch="agent/7-old", session="sid0", fix_rounds=3, impl={"summary": "old"},
                             abandoned={"ts": 5, "pr": "https://github.com/o/r/pull/5"})

    def test_it_starts_fresh_on_a_new_branch(self):
        self.abandon()
        self.change = True
        shipped = []
        lp = self.loop()
        lp._ship = lambda run, *a: shipped.append(dict(run.s)) or True
        self.tr.issue["labels"] = ["ready-for-agent"]
        ok, run = self.run_ticket(lp)
        self.assertTrue(ok)
        [s] = shipped
        self.assertEqual(s["branch"], "agent/7-old-2")
        self.assertEqual(s["session"], "sid1")
        self.assertEqual(s["impl"]["summary"], "s")
        self.assertIsNone(s.get("pr"))
        self.assertEqual(s.get("fix_rounds") or 0, 0)
        self.assertEqual(s["previous"][0]["pr"], "https://github.com/o/r/pull/5")
        self.assertEqual(s["overrides"][-1]["was"], "abandoned")
        self.assertIn("started fresh", "\n".join(report.run_lines(s)))

    def test_pick_checks_it_like_a_new_ticket(self):
        self.abandon()
        self.tr.untrusted_why = "author not trusted"
        with redirect_stderr(io.StringIO()):
            self.assertIsNone(self.loop().pick(7))


class StatusCommand(unittest.TestCase):
    """`status` only reads; `status --sync` reconciles first (labels, close, worktree removal)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        git(self.tmp.name, "init", "-q")
        (Path(self.tmp.name) / ".agent").mkdir()
        (Path(self.tmp.name) / ".agent" / "config.json").write_text('{"gates": []}')
        cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, cwd)

    def status(self, *args):
        from agentkit import cli
        calls = []

        class FakeLoop:
            scope = None

            def __init__(self, cfg, keys=None):
                pass

            def reconcile(self):
                calls.append("reconcile")

            def status_lines(self):
                calls.append("status_lines")
                return ["READY   #1 x"]

            def status_block(self):
                return "no tickets touched"

        with mock.patch("agentkit.loop.Loop", FakeLoop), redirect_stderr(io.StringIO()), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(cli.main(["status", *args]), 0)
        self.assertIn("READY   #1 x", out.getvalue())
        return calls

    def test_status_does_not_reconcile(self):
        self.assertEqual(self.status(), ["status_lines"])

    def test_status_sync_reconciles_first(self):
        self.assertEqual(self.status("--sync"), ["reconcile", "status_lines"])


class Flaky(FakeTrackerBase):
    """A tracker with no tickets whose issues(refresh=True) fails `fails` times like a gh outage."""

    def __init__(self, fails):
        self.fails = fails

    def issues(self, refresh=False):
        if refresh and self.fails:
            self.fails -= 1
            raise RuntimeError("command failed (1): gh issue list: HTTP 502")
        return {}

    def candidates(self):
        return []


class WaitRetries(unittest.TestCase):
    """run --wait: a gh error at the top of a pass is retried after 30/60/120 s, logged and kept in retries.jsonl;
    the run exits (code 1) only when the last retry fails too."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = config(_root=self.tmp.name, loop={"refine": "off"})
        self.slept = []

    def run_loop(self, fails, wait=True):
        lp = Loop(self.cfg, tracker=Flaky(fails), sleep=self.slept.append)
        lp._refused = lambda: False
        with redirect_stderr(io.StringIO()) as err:
            code = lp.run(wait=wait)
        return code, err.getvalue(), util.read_jsonl(Path(self.tmp.name) / ".agent" / "runs" / "retries.jsonl")

    def test_one_transient_error_is_retried_and_logged(self):
        code, log, rows = self.run_loop(1)
        self.assertEqual(code, 0)
        self.assertEqual(self.slept, [30])
        self.assertIn("gh error (try 1 of 4)", log)
        self.assertIn("HTTP 502", log)
        [row] = rows
        self.assertEqual({k: row[k] for k in ("action", "try", "sleep")}, {"action": "retry", "try": 1, "sleep": 30})

    def test_it_exits_only_after_the_last_retry(self):
        code, log, rows = self.run_loop(4)
        self.assertEqual(code, 1)
        self.assertEqual(self.slept, [30, 60, 120])
        self.assertEqual([r["action"] for r in rows], ["retry", "retry", "retry", "gave_up"])
        self.assertIn("giving up", log)

    def test_without_wait_the_error_is_not_retried(self):
        with self.assertRaises(RuntimeError):
            self.run_loop(1, wait=False)
        self.assertEqual(self.slept, [])

    def test_report_and_doctor_show_them(self):
        from agentkit import doctor
        self.run_loop(4)
        self.assertEqual(report.retries_line(Path(self.tmp.name) / ".agent" / "runs"),
                         "gh retries in run --wait: 3, gave up 1")
        [res] = doctor.check_retries(doctor.Ctx(self.cfg, None, None, None))
        self.assertTrue(res["warn"])
        self.assertIn("gave up 1", res["hint"])


class ReviewFixes(unittest.TestCase):
    """Fixes from the #46 review: per-run reconcile errors, needs-human cleared on close, LLM errors not retried,
    parallel selection retried, a parallel batch restarts an abandoned ticket."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = config(_root=self.tmp.name, loop={"refine": "off"})
        self.slept = []

    def test_one_closed_pr_failing_does_not_stop_the_others(self):
        Run(self.cfg, 7).set(key="#7", status="pr_open", pr="u7", branch="b7")
        Run(self.cfg, 8).set(key="#8", status="pr_open", pr="u8", branch="b8")
        tr = Tracker()
        tr.prs = {"u7": {"state": "CLOSED"}, "u8": {"state": "MERGED"}}
        tr.broken.add("remove_label")
        lp = Loop(self.cfg, tracker=tr)
        lp._cleanup = lambda r: None
        with redirect_stderr(io.StringIO()) as err:
            lp.reconcile()
        self.assertEqual(Run(self.cfg, 7)["status"], "pr_open")
        self.assertEqual(Run(self.cfg, 8)["status"], "done")
        self.assertIn("#7: reconcile failed", err.getvalue())

    def test_a_closed_draft_pr_clears_needs_human_too(self):
        Run(self.cfg, 7).set(key="#7", status="needs_human", pr="u7", branch="b7")
        tr = Tracker(labels=("needs-human",))
        tr.prs = {"u7": {"state": "CLOSED"}}
        lp = Loop(self.cfg, tracker=tr)
        lp._cleanup = lambda r: None
        with redirect_stderr(io.StringIO()):
            lp.reconcile()
        self.assertEqual(tr.issue["labels"], [])
        self.assertEqual(Run(self.cfg, 7)["status"], "abandoned")

    def test_an_llm_error_while_picking_is_not_retried(self):
        from agentkit.llm import LLMError
        lp = Loop(self.cfg, tracker=Flaky(0), sleep=self.slept.append)
        lp._refused = lambda: False
        lp.pick = mock.Mock(side_effect=LLMError("refine: timed out"))
        with redirect_stderr(io.StringIO()), self.assertRaises(LLMError):
            lp.run(wait=True)
        self.assertEqual(self.slept, [])
        self.assertEqual(lp.pick.call_count, 1)

    def test_a_gh_error_choosing_a_parallel_batch_is_retried(self):
        cfg = config(_root=self.tmp.name, loop={"refine": "off", "parallel": 2}, merge={"max_open_prs": 3})
        tr = Flaky(0)
        fails = [1]

        def candidates():
            if fails[0]:
                fails[0] -= 1
                raise RuntimeError("command failed (1): gh api graphql: HTTP 502")
            return []
        tr.candidates = candidates
        lp = Loop(cfg, tracker=tr, sleep=self.slept.append)
        lp._refused = lambda: False
        with redirect_stderr(io.StringIO()):
            self.assertEqual(lp.run(wait=True), 0)
        self.assertEqual(self.slept, [30])

    def test_a_parallel_batch_starts_an_abandoned_ticket_fresh(self):
        cfg = config(_root=self.tmp.name, loop={"refine": "off", "parallel": 2}, merge={"max_open_prs": 3})
        Run(cfg, 7).set(key="#7", status="abandoned", branch="agent/7-old", session="sid0", pr="u7")
        issues = [{"number": n, "title": f"T{n}", "body": "", "labels": ["ready-for-agent"], "state": "OPEN",
                   "key": f"#{n}", "blocked_by": [], "unmet": [], "untrusted": None} for n in (7, 8)]
        tr = Flaky(0)
        tr.candidates = lambda: issues
        lp = Loop(cfg, tracker=tr, child_cmd=lambda n: [sys.executable, "-c", "pass"])
        branches = {}
        lp.workspace = lambda run, issue: branches.setdefault(run["number"], run["branch"])
        with redirect_stderr(io.StringIO()):
            lp._batch(2)
        self.assertEqual(branches[7], "agent/7-old-2")
        run = Run(cfg, 7)
        self.assertIsNone(run["session"])
        self.assertEqual(run["previous"][0]["pr"], "u7")
        self.assertEqual(run["status"], "queued")


    def test_a_parallel_batch_starts_a_ticket_stopped_by_injection_fresh(self):
        cfg = config(_root=self.tmp.name, loop={"refine": "off", "parallel": 2}, merge={"max_open_prs": 3})
        Run(cfg, 7).set(key="#7", status="needs_human", branch="agent/7-old", session="sid0",
                        failure={"ts": 1, "reason": "possible prompt injection reported by implement", "kind": "injection"})
        issues = [{"number": n, "title": f"T{n}", "body": "", "labels": ["ready-for-agent"], "state": "OPEN",
                   "key": f"#{n}", "blocked_by": [], "unmet": [], "untrusted": None} for n in (7, 8)]
        tr = Flaky(0)
        tr.candidates = lambda: issues
        lp = Loop(cfg, tracker=tr, child_cmd=lambda n: [sys.executable, "-c", "pass"])
        branches = {}
        lp.workspace = lambda run, issue: branches.setdefault(run["number"], run["branch"])
        with redirect_stderr(io.StringIO()):
            lp._batch(2)
        run = Run(cfg, 7)
        self.assertEqual(branches[7], "agent/7-old-2")
        self.assertIsNone(run["session"])  # the child implements again instead of resuming
        self.assertEqual(run["status"], "queued")


class GuardHooksRequired(Repo):
    """run and address refuse while the guard hook is in neither origin/<base>'s .claude/settings.json nor the
    user's settings (guard.required: false overrides)."""

    def setUp(self):
        super().setUp()
        self.cfg["guard"]["required"] = True

    def guarded_loop(self, user_settings=None):
        return Loop(self.cfg, claude=self.claude, tracker=self.tr, environ={"PATH": "/usr/bin:/bin"},
                    user_settings=user_settings or Path(self.tmp.name) / "home" / ".claude" / "settings.json")

    def refused(self, lp):
        with redirect_stderr(io.StringIO()) as err:
            got = lp._refused()
        return got, err.getvalue()

    def commit_hooks(self, settings):
        (self.repo / ".claude").mkdir(exist_ok=True)
        (self.repo / ".claude" / "settings.json").write_text(json.dumps(settings))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "hooks")

    def test_run_refuses_without_committed_guard_hooks(self):
        with redirect_stderr(io.StringIO()) as err:
            code = self.guarded_loop().run()
        self.assertEqual(code, 2)
        self.assertIn("guard hook", err.getvalue())
        self.assertIn("agent-kit hooks install", err.getvalue())
        self.assertIn("guard.required", err.getvalue())

    def test_address_refuses_too(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.guarded_loop().address_now(7), 2)

    def test_hooks_committed_but_not_pushed_still_refuse(self):
        self.commit_hooks(hooks.merge({}))
        self.assertTrue(self.refused(self.guarded_loop())[0])

    def test_hooks_on_origin_base_pass(self):
        self.commit_hooks(hooks.merge({}))
        git(self.repo, "push", "-q", "origin", "main")
        self.assertEqual(self.refused(self.guarded_loop()), (False, ""))

    def test_hooks_in_user_settings_pass(self):
        user = Path(self.tmp.name) / "home" / ".claude" / "settings.json"
        user.parent.mkdir(parents=True)
        user.write_text(json.dumps(hooks.merge({})))
        self.assertFalse(self.refused(self.guarded_loop(user))[0])

    def test_other_hooks_without_the_guard_refuse(self):
        s = hooks.merge({})
        del s["hooks"]["PreToolUse"]
        self.commit_hooks(s)
        git(self.repo, "push", "-q", "origin", "main")
        self.assertTrue(self.refused(self.guarded_loop())[0])

    def test_required_false_overrides(self):
        self.cfg["guard"]["required"] = False
        self.assertFalse(self.refused(self.guarded_loop())[0])

if __name__ == "__main__":
    unittest.main()

