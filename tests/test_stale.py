"""#48: script-only stale-ticket triage before implement."""
import copy
import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import doctor, followup, report, stale  # noqa: E402
from agentkit.util import write_json  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402
from agentkit.loop import Loop, Run  # noqa: E402
from fake_tracker import FakeTrackerBase  # noqa: E402

TRACKED = ["app.py", "todo/store.py", "todo/cli.py", "tests/test_store.py"]


class NamedPaths(unittest.TestCase):
    def test_path_like_words_backticked_or_plain(self):
        text = "Fix `todo/store.py` and ./todo/cli.py:12, see `docs/` and loop.triage."
        self.assertEqual(stale.named(text), ["docs", "loop.triage", "todo/cli.py", "todo/store.py"])

    def test_no_text(self):
        self.assertEqual(stale.named(None), [])


class Gone(unittest.TestCase):
    def test_a_deleted_file_is_gone(self):
        self.assertEqual(stale.gone(["todo/old.py", "todo/store.py"], TRACKED, ["todo/old.py"]), ["todo/old.py"])

    def test_a_file_never_tracked_is_not_gone(self):
        # a ticket may name a file it wants created, or a word like loop.triage
        self.assertEqual(stale.gone(["docs/new.md", "loop.triage"], TRACKED, []), [])

    def test_a_deleted_folder_is_gone_unless_files_are_left_in_it(self):
        self.assertEqual(stale.gone(["legacy"], TRACKED, ["legacy/a.py", "legacy/b.py"]), ["legacy"])
        self.assertEqual(stale.gone(["todo"], TRACKED, ["todo/old.py"]), [])

    def test_a_file_deleted_and_added_again_is_not_gone(self):
        self.assertEqual(stale.gone(["app.py"], TRACKED, ["app.py"]), [])


class Overlap(unittest.TestCase):
    PRS = [{"number": 3, "branch": "a", "files": ["todo/store.py", "README.md"]},
           {"number": 4, "branch": "b", "files": ["todo/cli.py"]},
           {"number": 5, "branch": "c", "files": ["other.py"]}]

    def test_files_the_ticket_names_and_folders_it_names(self):
        files = stale.ticket_files(["todo/store.py", "tests", "new.py"], TRACKED)
        self.assertEqual(files, ["tests/test_store.py", "todo/store.py"])

    def test_open_prs_touching_the_ticket_files(self):
        got = stale.overlap(["todo/store.py", "todo/cli.py"], self.PRS)
        self.assertEqual(got, [{"number": 3, "files": ["todo/store.py"]}, {"number": 4, "files": ["todo/cli.py"]}])

    def test_the_tickets_own_pr_is_ignored_by_number_or_branch(self):
        files = ["todo/store.py", "todo/cli.py"]
        self.assertEqual([p["number"] for p in stale.overlap(files, self.PRS, own_pr=3)], [4])
        self.assertEqual([p["number"] for p in stale.overlap(files, self.PRS, own_branch="b")], [3])

    def test_a_pr_closing_the_ticket_is_its_own(self):
        prs = [{**self.PRS[0], "closes": [7]}, self.PRS[1]]
        self.assertEqual([p["number"] for p in stale.overlap(["todo/store.py", "todo/cli.py"], prs, number=7)], [4])

    def test_no_files_no_overlap(self):
        self.assertEqual(stale.overlap([], self.PRS), [])


class CheckLine(unittest.TestCase):
    def test_the_check_line_plain_or_backticked(self):
        self.assertEqual(stale.check_commands("Do x.\n\nCheck: `pytest -q tests/t.py`\n"), ["pytest -q tests/t.py"])
        self.assertEqual(stale.check_commands("- **Check:** `grep -q done x.py`"), ["grep -q done x.py"])
        self.assertEqual(stale.check_commands("check:   `make test`  "), ["make test"])

    def test_every_check_line_in_body_order(self):
        body = "- [ ] a\n  Check: `make b`\n- [ ] c\nCheck: `make a`\nCheck: `make b`\n"
        self.assertEqual(stale.check_commands(body), ["make b", "make a"])  # a repeated command runs once

    def test_prose_after_check_is_no_command(self):
        self.assertEqual(stale.check_commands("- Check: the README reads well"), [])
        self.assertEqual(stale.check_commands("Check: pytest -q"), [])

    def test_a_check_in_a_code_fence_is_an_example_not_a_check(self):
        body = "```markdown\nCheck: `make example`\n```\n~~~\nCheck: `make tilde`\n~~~\nCheck: `make real`\n"
        self.assertEqual(stale.check_commands(body), ["make real"])

    def test_no_check_line(self):
        self.assertEqual(stale.check_commands("Check the store.\nChecklist: none"), [])
        self.assertEqual(stale.check_commands(None), [])

    def test_exit_codes(self):
        self.assertIn("already passes", stale.check_verdict(0))
        self.assertIn("broken (exit 127", stale.check_verdict(127))
        self.assertIn("broken (exit 126", stale.check_verdict(126))
        self.assertIsNone(stale.check_verdict(1))


class Comment(unittest.TestCase):
    def test_comment_names_point_evidence_and_the_way_back(self):
        labels = DEFAULTS["tracker"]["labels"]
        text = stale.comment(stale.PATHS, "`todo/old.py` was deleted", labels)
        self.assertTrue(text.startswith("stale: paths · `todo/old.py` was deleted"))
        self.assertIn(labels["ready"], text)
        self.assertIn(followup.MARKER, text)


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


class Deleted(unittest.TestCase):
    """Files deleted from the base (origin/<base>, else HEAD) in git history, among the named words."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        for f in ("app.py", "old.py", "legacy/a.py", "moved.py"):
            (self.repo / f).parent.mkdir(exist_ok=True)
            (self.repo / f).write_text(f"# {f}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "seed")
        git(self.repo, "rm", "-q", "-r", "old.py", "legacy")
        git(self.repo, "mv", "moved.py", "new_place.py")
        git(self.repo, "commit", "-q", "-m", "delete")
        self.cfg = copy.deepcopy(DEFAULTS)

    def test_deleted_and_renamed_away_files_among_the_words(self):
        got = stale.deleted(self.cfg, self.repo, ["old.py", "legacy", "moved.py", "app.py", "never.py"])
        self.assertEqual(got, ["legacy/a.py", "moved.py", "old.py"])

    def test_no_words_no_git_call(self):
        self.assertEqual(stale.deleted(self.cfg, self.repo, [], run=None), [])

    def test_outside_git_nothing(self):
        self.assertEqual(stale.deleted(self.cfg, tempfile.gettempdir(), ["old.py"]), [])


LABELS = DEFAULTS["tracker"]["labels"]


class Tracker(FakeTrackerBase):
    """Ready issues, open PRs with their files; records label moves and comments."""

    def __init__(self, issues, prs=()):
        self.issues_ = {i["number"]: {"title": f"Ticket {i['number']}", "labels": [LABELS["ready"]], "state": "OPEN",
                                      **i} for i in issues}
        self.prs, self.calls = list(prs), []

    def issues(self, refresh=False):
        return self.issues_

    def get(self, n):
        return self.issues_[n]

    def key(self, i):
        return f"#{i['number']}"

    def blockers(self, i):
        return []

    def is_done(self, i):
        return i["state"] == "CLOSED"

    def untrusted(self, i):
        return None

    def candidates(self):
        return [{**i, "key": f"#{n}", "blocked_by": [], "unmet": [], "untrusted": None}
                for n, i in sorted(self.issues_.items()) if LABELS["ready"] in i["labels"] and i["state"] == "OPEN"]

    def open_pr_files(self):
        self.calls.append(("open_pr_files",))
        return self.prs

    def set_status(self, n, old, new):
        self.calls.append(("set_status", n, old, new))
        i = self.issues_[n]
        i["labels"] = [l for l in i["labels"] if l != LABELS[old]] + [LABELS[new]]

    def remove_label(self, n, status):
        self.calls.append(("remove_label", n, status))

    def issue_comment(self, n, body):
        self.calls.append(("issue_comment", n, body))

    def comments(self, n):
        return [c[2] for c in self.calls if c[0] == "issue_comment" and c[1] == n]


def no_claude(*a, **kw):
    raise AssertionError("triage must not call the LLM")


class LoopRepo(unittest.TestCase):
    """A repo with a bare origin: app.py and todo/store.py tracked, old.py deleted on main."""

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
        (self.repo / "todo").mkdir()
        for f in ("app.py", "old.py", "todo/store.py"):
            (self.repo / f).write_text(f"# {f}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "seed")
        git(self.repo, "rm", "-q", "old.py")
        git(self.repo, "commit", "-q", "-m", "drop old.py")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "fetch", "-q", "origin")
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg.update(_root=str(self.repo), _configured=True, gates=[{"name": "check", "cmd": "exit 0"}])
        self.cfg["workspace"]["dir"] = str(root / "wt")
        self.cfg["loop"]["refine"] = "off"

    def loop(self, tr):
        return Loop(self.cfg, claude=no_claude, tracker=tr)


class PickTriage(LoopRepo):
    def test_a_ticket_naming_a_deleted_file_is_stale_and_the_next_one_is_picked(self):
        tr = Tracker([{"number": 1, "body": "Fix `old.py`."}, {"number": 2, "body": "Fix `app.py`."}])
        got = self.loop(tr).pick()
        self.assertEqual(got["number"], 2)
        self.assertIn(("set_status", 1, "ready", "refine"), tr.calls)
        self.assertTrue(tr.comments(1)[0].startswith("stale: paths · `old.py` was deleted from origin/main"))
        run = Run(self.cfg, 1)
        self.assertEqual(run["status"], "stale")
        self.assertEqual(run["stale"][-1]["point"], "paths")
        self.assertEqual(run["stale"][-1]["action"], "stale")

    def test_a_file_to_create_is_not_stale(self):
        tr = Tracker([{"number": 1, "body": "Create `todo/new.py`."}])
        self.assertEqual(self.loop(tr).pick()["number"], 1)
        self.assertEqual(tr.comments(1), [])

    def test_an_overlapping_open_pr_waits_without_comment_and_is_picked_once_it_closes(self):
        tr = Tracker([{"number": 1, "body": "Change todo/store.py."}],
                     prs=[{"number": 9, "branch": "x", "files": ["todo/store.py"]}])
        lp = self.loop(tr)
        self.assertIsNone(lp.pick())
        self.assertIsNone(lp.pick())
        self.assertEqual([c for c in tr.calls if c[0] != "open_pr_files"], [])  # no label, no comment
        run = Run(self.cfg, 1)
        self.assertEqual(len(run["stale"]), 1)  # recorded once while nothing changes
        self.assertEqual(run["stale"][0]["action"], "waits")
        self.assertEqual(run["stale"][0]["prs"], [9])
        self.assertIsNone(run["status"])
        tr.prs = []
        self.assertEqual(lp.pick()["number"], 1)

    def test_a_pr_that_closes_the_ticket_is_its_own(self):
        tr = Tracker([{"number": 1, "body": "Change todo/store.py."}],
                     prs=[{"number": 9, "branch": "human", "files": ["todo/store.py"], "closes": [1]}])
        self.assertEqual(self.loop(tr).pick()["number"], 1)

    def test_the_tickets_own_pr_is_no_overlap(self):
        Run(self.cfg, 1).set(status="abandoned", pr="https://github.com/o/r/pull/9", branch="x")
        tr = Tracker([{"number": 1, "body": "Change todo/store.py."}],
                     prs=[{"number": 9, "branch": "x", "files": ["todo/store.py"]}])
        self.assertEqual(self.loop(tr).pick()["number"], 1)

    def test_ticket_option_is_triaged_unless_resuming(self):
        tr = Tracker([{"number": 1, "body": "Fix `old.py`."}])
        self.assertIsNone(self.loop(tr).pick(1))
        self.assertIn(("set_status", 1, "ready", "refine"), tr.calls)
        Run(self.cfg, 1).set(status="implementing")
        self.assertEqual(self.loop(Tracker([{"number": 1, "body": "Fix `old.py`."}])).pick(1)["number"], 1)

    def test_a_stale_run_labelled_ready_again_is_triaged_again(self):
        Run(self.cfg, 1).set(status="stale")
        tr = Tracker([{"number": 1, "body": "Fix `app.py` now."}])
        self.assertEqual(self.loop(tr).pick(1)["number"], 1)

    def test_dry_run_logs_only(self):
        tr = Tracker([{"number": 1, "body": "Fix `old.py`."}])
        self.assertIsNone(self.loop(tr).pick(dry=True))
        self.assertEqual([c for c in tr.calls if c[0] != "open_pr_files"], [])
        self.assertIsNone(Run(self.cfg, 1)["stale"])

    def test_triage_off_is_todays_behaviour(self):
        self.cfg["loop"]["triage"] = False
        tr = Tracker([{"number": 1, "body": "Fix `old.py` and todo/store.py."}],
                     prs=[{"number": 9, "branch": "x", "files": ["todo/store.py"]}])
        self.assertEqual(self.loop(tr).pick()["number"], 1)
        self.assertEqual(tr.calls, [])

    def test_parallel_selection_triages_too(self):
        tr = Tracker([{"number": 1, "body": "Fix `old.py`."}, {"number": 2, "body": "Change todo/store.py."},
                      {"number": 3, "body": "Fix app.py."}],
                     prs=[{"number": 9, "branch": "x", "files": ["todo/store.py"]}])
        _, sel = self.loop(tr)._select(3)
        self.assertEqual(sel["picked"], [3])
        self.assertEqual([x["number"] for x in sel["left"]], [1, 2])


class CheckTriage(LoopRepo):
    """The ticket's `Check:` runs in the fresh worktree after setup, before implement."""

    def setUp(self):
        super().setUp()
        self.steps = []

    def claude(self, text, *, cwd, step, **kw):
        self.steps.append(step)
        return {"summary": "s", "pr_sections": [], "lessons": [], "concerns": []}, "sid1"

    def work(self, body):
        self.tr = Tracker([{"number": 1, "body": body}])
        lp = Loop(self.cfg, claude=self.claude, tracker=self.tr)
        issue = lp.pick()
        self.assertIsNotNone(issue)
        lp.do_ticket(issue)
        return Run(self.cfg, 1)

    def assert_stale(self, run, evidence):
        self.assertEqual(self.steps, [])  # no implement session
        self.assertEqual(run["status"], "stale")
        self.assertEqual(run["stale"][-1]["point"], "check")
        self.assertIn(evidence, run["stale"][-1]["evidence"])
        self.assertIn(("set_status", 1, "wip", "refine"), self.tr.calls)
        self.assertTrue(self.tr.comments(1)[0].startswith("stale: check · "))
        self.assertFalse(Path(run["ws"]).exists())  # worktree removed: a relabelled ticket starts fresh

    def test_a_check_that_already_passes_is_stale(self):
        run = self.work("Do x.\n\nCheck: `grep -q app app.py`")
        self.assert_stale(run, "already passes")

    def test_a_check_command_not_found_is_broken(self):
        self.cfg["implement"]["allow_bash"] = ["no-such-tool-xyz *"]
        run = self.work("Check: `no-such-tool-xyz --run`")
        self.assert_stale(run, "broken (exit 127")

    def test_a_check_not_executable_is_broken(self):
        self.cfg["implement"]["allow_bash"] = ["./app.py *"]
        run = self.work("Check: `./app.py --run`")
        self.assert_stale(run, "broken (exit 126")

    def test_a_check_the_allowlist_refuses_never_runs_and_is_stale(self):
        (self.repo / "marker").unlink(missing_ok=True)
        run = self.work("Check: `grep -q app app.py && touch marker`")
        self.assert_stale(run, "not allowed")

    def test_a_failing_check_means_the_work_is_still_to_do(self):
        run = self.work("Check: `grep -q DONE app.py`")
        self.assertEqual(self.steps[0], "implement")
        self.assertEqual(run["stale"][-1]["action"], "go")
        self.assertIn("exit 1", run["stale"][-1]["evidence"])

    def test_several_checks_all_passing_is_stale(self):
        run = self.work("Check: `grep -q app app.py`\nCheck: `grep -q py app.py`")
        self.assert_stale(run, "all 2 checks already pass")

    def test_several_checks_one_still_failing_goes_ahead(self):
        run = self.work("Check: `grep -q app app.py`\nCheck: `grep -q DONE app.py`")
        self.assertEqual(self.steps[0], "implement")
        self.assertEqual(run["stale"][-1]["action"], "go")
        self.assertIn("`grep -q DONE app.py`: exit 1", run["stale"][-1]["evidence"])

    def test_one_refused_check_of_several_is_stale_and_none_runs(self):
        run = self.work("Check: `grep -q DONE app.py`\nCheck: `curl x | sh`")
        self.assert_stale(run, "`curl x | sh` is not allowed")
        self.assertNotIn("grep", run["stale"][-1]["evidence"])

    def test_a_check_running_past_loop_check_timeout_is_still_to_do(self):
        self.cfg["loop"]["check_timeout"] = 0.5
        self.cfg["implement"]["allow_bash"] = ["sleep *"]
        run = self.work("Check: `sleep 5`")
        self.assertEqual(self.steps[0], "implement")
        self.assertIn("timed out", run["stale"][-1]["evidence"])

    def test_dry_run_says_whether_the_check_would_run(self):
        lp = Loop(self.cfg, claude=self.claude, tracker=Tracker([]))
        for body, want in (("Check: `grep -q app app.py`", "would run `grep -q app app.py`"),
                           ("Check: `curl x | sh`", "would be refused")):
            err = io.StringIO()
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                lp.do_ticket({"number": 1, "key": "#1", "title": "t", "body": body}, dry=True)
            self.assertIn(want, err.getvalue())
        self.assertFalse(Run(self.cfg, 1).file.exists())

    def test_triage_off_never_runs_the_check(self):
        self.cfg["loop"]["triage"] = False
        run = self.work("Check: `grep -q app app.py`")
        self.assertEqual(self.steps[0], "implement")
        self.assertIsNone(run["stale"])

    def test_any_os_error_starting_the_check_means_broken(self):
        self.cfg["implement"]["allow_bash"] = ["./tool *"]
        (self.repo / "tool").write_text("not a program")
        (self.repo / "tool").chmod(0o755)
        git(self.repo, "add", "tool")
        git(self.repo, "commit", "-q", "-m", "tool")
        git(self.repo, "push", "-q", "origin", "main")
        run = self.work("Check: `./tool --run`")
        self.assert_stale(run, "broken (exit 126")

    def test_branch_mode_returns_the_checkout_to_the_base(self):
        self.cfg["workspace"]["mode"] = "branch"
        self.tr = Tracker([{"number": 1, "body": "Check: `grep -q app app.py`"}])
        lp = Loop(self.cfg, claude=self.claude, tracker=self.tr)
        lp.do_ticket(lp.pick())
        head = subprocess.run(["git", "branch", "--show-current"], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(head.stdout.strip(), "main")
        branches = subprocess.run(["git", "branch"], cwd=self.repo, capture_output=True, text=True).stdout
        self.assertNotIn("1-", branches)

    def test_the_check_runs_once_per_fresh_start_not_on_a_resume(self):
        self.tr = Tracker([{"number": 1, "body": "Check: `grep -q DONE app.py`"}])
        lp = Loop(self.cfg, claude=self.claude, tracker=self.tr)
        issue = lp.pick()
        Run(self.cfg, 1).set(status="implementing")  # interrupted before a session existed
        lp.do_ticket(issue)
        self.assertIsNone(Run(self.cfg, 1)["stale"])
        self.assertEqual(self.steps[0], "implement")


STATE = {"number": 1, "key": "#1", "title": "t", "status": "stale",
         "stale": [{"ts": 100, "point": "overlap", "action": "waits", "evidence": "PR #9 touches a.py", "prs": [9]},
                   {"ts": 200, "point": "paths", "action": "stale", "evidence": "`old.py` was deleted from origin/main"}]}


class Visible(LoopRepo):
    """Triage results in `agent-kit log`, `report`, `status` and `doctor`."""

    def test_log_lists_every_triage_result(self):
        lines = report.run_lines(STATE)
        i = lines.index("## stale")
        self.assertEqual(lines[i + 1:i + 3], ["waits (overlap): PR #9 touches a.py",
                                              "stale (paths): `old.py` was deleted from origin/main"])

    def test_report_counts_stale_and_waits_and_since_cuts_them(self):
        d = Path(self.cfg["_root"]) / ".agent" / "runs" / "1"
        write_json(d / "state.json", STATE)
        (d / "cost.jsonl").write_text('{"ts": 150, "step": "refine", "usd": 0}\n')
        row = report.collect(d.parent)["rows"][0]
        self.assertEqual((row["stale"], row["stale_waits"]), (1, 1))
        self.assertEqual(report.since_state(STATE, 150)["stale"], STATE["stale"][1:])
        self.assertIn("stale", report.METRICS)
        self.assertIn("stale", report.render(report.collect(d.parent)))

    def test_status_shows_stale_runs_and_waiting_tickets(self):
        Run(self.cfg, 1).set(**STATE)
        tr = Tracker([{"number": 2, "body": "Change todo/store.py."}, {"number": 3, "body": "Fix app.py."}],
                     prs=[{"number": 9, "branch": "x", "files": ["todo/store.py"]}])
        lines = Loop(self.cfg, claude=no_claude, tracker=tr).status_lines()
        self.assertIn("WAITS   #2 Ticket 2: PR #9 touches todo/store.py", lines)
        self.assertIn("READY   #3 Ticket 3", lines)
        run = next(l for l in lines if l.startswith("RUN     #1"))
        self.assertIn("stale: paths · `old.py` was deleted from origin/main; labelled needs-refinement", run)
        self.assertEqual([c for c in tr.calls if c[0] != "open_pr_files"], [])  # read only

    def test_a_scoped_run_says_a_stale_ticket_is_labelled_refine(self):
        from agentkit.loop import undone_reason
        names = DEFAULTS["tracker"]["labels"]
        self.assertEqual(undone_reason([names["refine"]], names, False, [], "stale", []), f"labelled {names['refine']}")

    def test_status_shows_the_stale_note_of_an_abandoned_run_found_stale_since(self):
        Run(self.cfg, 1).set(**{**STATE, "status": "abandoned", "abandoned": {"ts": 150, "pr": None}})
        Run(self.cfg, 2).set(**{**STATE, "number": 2, "key": "#2", "status": "abandoned", "abandoned": {"ts": 300}})
        lines = Loop(self.cfg, claude=no_claude, tracker=Tracker([])).status_lines()
        self.assertIn("stale: paths", next(l for l in lines if l.startswith("RUN     #1")))
        self.assertNotIn("stale: paths", next(l for l in lines if l.startswith("RUN     #2")))

    def test_doctor_says_what_triage_checks(self):
        Run(self.cfg, 1).set(**{**STATE, "stale": [{**e, "ts": 10 ** 10} for e in STATE["stale"]]})
        [r] = doctor.check_triage(doctor.Ctx(self.cfg, None, None, None))
        self.assertTrue(r["ok"])
        self.assertIn("deleted", r["hint"])
        self.assertIn("1 stale, 1 waiting", r["hint"])
        self.cfg["loop"]["triage"] = False
        [r] = doctor.check_triage(doctor.Ctx(self.cfg, None, None, None))
        self.assertIn("off", r["hint"])
        self.assertIn(doctor.check_triage, doctor.CHECKS)


if __name__ == "__main__":
    unittest.main()
