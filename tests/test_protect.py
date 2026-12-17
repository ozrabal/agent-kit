"""protect: what implement and fix sessions must not change; the guard side is in test_hooks."""
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import doctor, protect  # noqa: E402
from agentkit.config import DEFAULTS, runs_dir  # noqa: E402
from agentkit.loop import Loop, Run  # noqa: E402
from fake_tracker import FakeTrackerBase  # noqa: E402


def config(**over):
    cfg = copy.deepcopy(DEFAULTS)
    cfg.update(over)
    return cfg


TRACKED = ["scripts/check.sh", "tools/lint.py", "Makefile", "src/app.py", "tests/test_app.py", "ci/cfg.toml"]


class GateFiles(unittest.TestCase):
    def test_tracked_files_named_by_gate_autofix_and_file_gate_commands(self):
        cfg = config(gates=[{"name": "check", "cmd": "bash ./scripts/check.sh --strict"}, "make test"],
                     autofix=["python3 tools/lint.py --fix ."],
                     file_gates=[{"name": "cfg", "match": "*.py", "cmd": "mypy --config-file=ci/cfg.toml {file}"}])
        self.assertEqual(protect.gate_files(cfg, TRACKED), ["ci/cfg.toml", "scripts/check.sh", "tools/lint.py"])

    def test_folders_untracked_paths_and_plain_words_are_not_collected(self):
        cfg = config(gates=["python3 -m unittest discover -s tests", "pytest src", "scripts/missing.sh"])
        self.assertEqual(protect.gate_files(cfg, TRACKED), [])

    def test_a_gate_run_in_a_subfolder_names_files_relative_to_it(self):
        cfg = config(gates=[{"name": "web", "cmd": "bash ./check.sh ../tools/lint.py", "cwd": "scripts"}])
        tracked = TRACKED + ["scripts/check.sh"]
        self.assertEqual(protect.gate_files(cfg, tracked), ["scripts/check.sh", "tools/lint.py"])

    def test_a_command_shlex_cannot_split_is_read_word_by_word(self):
        cfg = config(gates=["sh scripts/check.sh 'unclosed"])
        self.assertEqual(protect.gate_files(cfg, TRACKED), ["scripts/check.sh"])


PATTERNS = DEFAULTS["guard"]["protected"]
FILES = ["scripts/check.sh"]


class Reason(unittest.TestCase):
    def test_protected_pattern_gate_file_and_ordinary_file(self):
        self.assertIn(".husky/**", protect.reason(".husky/pre-commit", PATTERNS, FILES, []))
        self.assertIn("gate", protect.reason("scripts/check.sh", PATTERNS, FILES, []))
        self.assertIsNone(protect.reason("src/app.py", PATTERNS, FILES, []))

    def test_a_file_the_ticket_names_is_unlocked_except_kit_internals(self):
        allowed = ["scripts/check.sh", ".github/workflows/ci.yml", ".claude/settings.json", ".agent/config.json"]
        self.assertIsNone(protect.reason("scripts/check.sh", PATTERNS, FILES, allowed))
        self.assertIsNone(protect.reason(".github/workflows/ci.yml", PATTERNS, FILES, allowed))
        self.assertIsNotNone(protect.reason(".github/workflows/release.yml", PATTERNS, FILES, allowed))
        self.assertIsNotNone(protect.reason(".claude/settings.json", PATTERNS, FILES, allowed))
        self.assertIsNotNone(protect.reason(".agent/config.json", PATTERNS, FILES, allowed))


class Named(unittest.TestCase):
    def test_protected_paths_the_ticket_text_names(self):
        text = ("Update `scripts/check.sh` to run lint.\nAlso fix ./.github/workflows/ci.yml, and see src/app.py; "
                "not scripts/check.shell or .husky (a folder).")
        self.assertEqual(protect.named(text, PATTERNS, FILES), [".github/workflows/ci.yml", "scripts/check.sh"])

    def test_a_gate_file_without_a_folder_or_dot_can_be_named(self):
        self.assertEqual(protect.named("Add a lint target to the Makefile.", PATTERNS, ["Makefile"]), ["Makefile"])
        self.assertEqual(protect.named("See Makefiles and MyMakefile", PATTERNS, ["Makefile"]), [])

    def test_no_text_names_nothing(self):
        self.assertEqual(protect.named("", PATTERNS, FILES), [])


class Findings(unittest.TestCase):
    def test_each_changed_protected_or_gate_file_is_a_major_finding(self):
        found = protect.findings(["src/app.py", "scripts/check.sh", ".husky/pre-commit", ".github/x.yml"],
                                 PATTERNS, FILES, [".github/x.yml"])
        self.assertEqual([(f["severity"], f["file"]) for f in found],
                         [("major", "scripts/check.sh"), ("major", ".husky/pre-commit")])
        self.assertIn("changes its own gates or CI", found[0]["issue"])
        self.assertIn("is run by a gate", found[0]["issue"])
        self.assertIn("name the file in the ticket", found[0]["fix"])

    def test_nothing_protected_changed(self):
        self.assertEqual(protect.findings(["src/app.py"], PATTERNS, FILES, []), [])


class Visible(unittest.TestCase):
    """`doctor` and `run --dry-run` show the protected list in effect."""

    def test_line_lists_patterns_gate_files_and_the_ticket_rule(self):
        cfg = config(gates=["sh scripts/check.sh"])
        self.assertEqual(protect.line(cfg, TRACKED),
                         ".git/**, .agent/**, .claude/**, .github/**, .husky/**, .githooks/**, **/.env*; gate files: "
                         "scripts/check.sh; a ticket that names a file unlocks it (not .git/**, .agent/**, .claude/**)")
        self.assertIn("gate files: none;", protect.line(config(), TRACKED))

    def test_problem_when_kit_internals_are_left_out(self):
        self.assertEqual(protect.problem(config()), "")
        cfg = config(guard={**DEFAULTS["guard"], "protected": [".github/**"]})
        self.assertIn(".git/**, .agent/**, .claude/**", protect.problem(cfg))

    def test_doctor_shows_the_effective_list(self):
        class Done:
            returncode, stdout = 0, "scripts/check.sh\nsrc/app.py\n"
        cfg = {**config(gates=["sh scripts/check.sh"]), "_root": "."}
        r = doctor.check_protected(doctor.Ctx(cfg, lambda *a, **k: Done(), None, None))[0]
        self.assertEqual((r["name"], r["ok"], r["warn"]), ("protected", True, False))
        self.assertIn("gate files: scripts/check.sh", r["hint"])
        cfg["guard"] = {**cfg["guard"], "protected": []}
        self.assertTrue(doctor.check_protected(doctor.Ctx(cfg, lambda *a, **k: Done(), None, None))[0]["warn"])

    def test_dry_run_logs_the_line(self):
        import io
        from contextlib import redirect_stderr
        with tempfile.TemporaryDirectory() as d:
            git(d, "init", "-q")
            (Path(d) / "check.sh").write_text("exit 0\n")
            git(d, "add", "check.sh")
            c = {**config(gates=["sh check.sh"]), "_root": d}
            c["loop"]["refine"] = "off"
            lp = Loop(c, claude=None, tracker=NoIssues(), environ={"PATH": "/bin"})
            err = io.StringIO()
            with redirect_stderr(err):
                lp.run(dry=True)
        self.assertIn(f"protected: {protect.line(c, ['check.sh'])}", err.getvalue())
        self.assertIn("gate files: check.sh;", err.getvalue())


class NoIssues:
    def issues(self, refresh=False):
        return {}

    def candidates(self):
        return []


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


class Tracker(FakeTrackerBase):
    """Just enough tracker for do_ticket with _ship stubbed."""

    def __init__(self, body):
        self.issue = {"number": 7, "title": "Ticket 7", "body": body, "labels": ["in-progress"], "state": "OPEN"}
        self.comments = []

    def get(self, n):
        return self.issue

    def set_status(self, n, old, new):
        self.issue["labels"] = [new]

    def comment(self, pr, body):
        self.comments.append(body)


class Flow(unittest.TestCase):
    """do_ticket on a repo with a bare origin and a tracked gate script; fake claude, _ship stubbed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        git(root, "init", "-q", "--bare", "-b", "main", "origin.git")
        self.repo = root / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        git(self.repo, "remote", "add", "origin", str(root / "origin.git"))
        (self.repo / ".gitignore").write_text(".agent/\n")
        (self.repo / "scripts/check.sh").write_text("exit 0\n")
        (self.repo / "app.py").write_text("x = 0\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "seed")
        git(self.repo, "push", "-q", "origin", "main")
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg.update(_root=str(self.repo), _configured=True, gates=[{"name": "check", "cmd": "sh scripts/check.sh"}])
        self.cfg["workspace"]["dir"] = str(root / "wt")
        self.cfg["loop"]["refine"] = "off"
        self.calls, self.shipped, self.seen = [], [], None
        self.edits = {"app.py": "x = 1\n"}
        self.fix_edits = {}

    def claude(self, text, *, cwd, step, **kw):
        self.calls.append(step)
        if step.startswith("fix-"):
            for f, body in self.fix_edits.items():
                (Path(cwd) / f).write_text(body)
            return {"summary": "s", "pr_sections": [], "lessons": [], "concerns": []}, "sid1"
        if step == "implement":
            self.seen = json.loads((runs_dir(self.cfg) / "7" / "state.json").read_text()).get("protected")
            for f, body in self.edits.items():
                (Path(cwd) / f).parent.mkdir(parents=True, exist_ok=True)
                (Path(cwd) / f).write_text(body)
            return {"summary": "s", "pr_sections": [], "lessons": [], "concerns": []}, "sid1"
        return {"criteria": [], "findings": [], "lessons": []}, "sid2"

    def run_ticket(self, body="Do x."):
        self.tr = tr = Tracker(body)
        lp = self.lp = Loop(self.cfg, claude=self.claude, tracker=tr)
        lp._ship = lambda run, ws, issue, impl, failure: self.shipped.append(failure) or True
        lp.do_ticket({**tr.issue, "key": "#7", "blocked_by": []})
        return json.loads((runs_dir(self.cfg) / "7" / "state.json").read_text())

    def test_gate_files_and_named_paths_are_recorded_before_implement(self):
        self.run_ticket("Update scripts/check.sh and .github/workflows/ci.yml.")
        self.assertEqual(self.seen, {"files": ["scripts/check.sh"], "allowed": [".github/workflows/ci.yml", "scripts/check.sh"]})

    def test_changing_a_gate_script_the_ticket_does_not_name_fails_before_the_review(self):
        self.edits["scripts/check.sh"] = "exit 0  # always green\n"
        st = self.run_ticket()
        [failure] = self.shipped
        self.assertEqual(failure["reason"], "changes its own gates or CI")
        self.assertIn("`scripts/check.sh`", failure["details"])
        self.assertEqual(self.calls, ["implement"])  # no review call, no fix rounds
        last = st["reviews"][-1]
        self.assertFalse(last["pass"])
        self.assertEqual([(f["severity"], f["file"]) for f in last["findings"]], [("major", "scripts/check.sh")])

    def test_a_ticket_that_names_the_gate_script_can_change_it(self):
        self.edits["scripts/check.sh"] = "exit 0  # stricter\n"
        self.run_ticket("Update `scripts/check.sh` to also lint.")
        self.assertEqual(self.shipped, [None])
        self.assertEqual(self.calls, ["implement", "review"])

    def test_a_review_skipped_as_docs_only_does_not_drop_the_finding(self):
        self.cfg["review"]["skip_paths"] = ["**/*.yml", "**/*.md"]
        self.edits = {".github/workflows/ci.yml": "on: push\n", "README.md": "x\n"}
        self.run_ticket()
        self.assertEqual(self.shipped[0]["reason"], "changes its own gates or CI")
        self.assertIn(".github/workflows/ci.yml", self.shipped[0]["details"])

    def test_a_deleted_or_renamed_gate_script_counts(self):
        self.edits = {}
        tr_claude = self.claude

        def claude(text, *, cwd, step, **kw):
            if step == "implement":
                git(cwd, "mv", "scripts/check.sh", "scripts/old.sh")
            return tr_claude(text, cwd=cwd, step=step, **kw)
        self.claude = claude
        self.run_ticket()
        self.assertEqual(self.shipped[0]["reason"], "changes its own gates or CI")  # checked before the gates
        self.assertIn("`scripts/check.sh`", self.shipped[0]["details"])
        self.assertEqual(self.calls, ["implement"])  # no gate fix rounds

    def test_a_follow_up_fix_that_changes_a_gate_script_is_not_pushed(self):
        self.run_ticket()
        self.fix_edits = {"scripts/check.sh": "exit 0  # CI is green now\n"}
        run = Run(self.cfg, 7)
        run.set(pr="https://x/pull/1", status="pr_open")
        self.assertEqual(self.lp._follow_fix(run, "ci", "CI fails:", "log", 1, 2, "fix CI"), "changes protected files")
        self.assertEqual(run["status"], "needs_human")
        self.assertIn("changes its own gates or CI; nothing was pushed", self.tr.comments[-1])
        self.assertIn("`scripts/check.sh`", self.tr.comments[-1])
        heads = subprocess.run(["git", "ls-remote", "--heads", "origin"], cwd=self.repo, capture_output=True, text=True)
        self.assertNotIn(run["branch"], heads.stdout)


if __name__ == "__main__":
    unittest.main()
