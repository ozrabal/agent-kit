"""#50: learned lessons go to an inbox and need promotion."""
import copy
import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # test_failure_states, also when run as tests.test_inbox

from agentkit import inbox, kb  # noqa: E402
from agentkit.config import DEFAULTS, runs_dir  # noqa: E402
from agentkit.util import read_jsonl, sh  # noqa: E402

FAKE_SECRET = "hunter2-" + "very-secret"  # built at runtime: the repo's secret scan reads this file
NOW = 1765440000  # 2025-12-11 08:00 UTC


def cfg_with(root, **kbc):
    c = copy.deepcopy(DEFAULTS)
    c["kb"].update(kbc)
    c["_root"] = str(root)
    return c


class TempRepo(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = cfg_with(self.root)
        self.kd = self.root / ".knowledge"

    def tearDown(self):
        self._tmp.cleanup()

    def lesson(self, text, kind="gotcha", key="T-1", step="implement"):
        return {"kind": kind, "text": text, "key": key, "step": step}


class Redact(unittest.TestCase):
    def test_token_like_strings_are_redacted(self):
        secrets = [
            "ghp_" + "a1B2" * 9,
            "github_pat_" + "11ABCDEFG0" * 6,
            "sk-ant-api03-" + "x9Y8" * 10,
            "sk-" + "Q" * 40,
            "AKIA" + "ABCDEFGHIJKLMNOP",
            "xoxb-" + "1234567890-abcdefghij",
            "glpat-" + "a" * 20,
            "eyJ" + "hbGciOiJIUzI1NiJ9." + "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0." + "dozjgNryP4J3jVmNHl0w5N",
            "-----BEGIN RSA " + "PRIVATE KEY-----",
            "sk_live_" + "4eC39HqLyjWDarjtT1zdp7dc",
            "AIza" + "SyD-9tSrke72PouQMnMX-a7eZSW0jkFMBWY",
        ]
        for secret in secrets:
            with self.subTest(secret=secret):
                got, hits = inbox.redact(f"use {secret} for the API", DEFAULTS, environ={})
                self.assertEqual((got, hits), (f"use {inbox.REDACTED} for the API", 1))

    def test_values_of_secret_named_env_vars_are_redacted(self):
        got, hits = inbox.redact("connect with hunter2-very-secret please", DEFAULTS,
                                 environ={"DB_PASSWORD": FAKE_SECRET, "HOME": "/home/x"})
        self.assertEqual((got, hits), (f"connect with {inbox.REDACTED} please", 1))

    def test_only_the_value_of_a_secret_assignment_is_redacted(self):
        pw, key = "DB_" + "PASSWORD", "api" + "_key"  # built at runtime: the repo's secret scan reads this file
        text = f'set {pw}=' + "s3cr3t-value-1" + f' and {key}: "' + "abcdef123456" + '", token = [redacted]'
        got, hits = inbox.redact(text, DEFAULTS, environ={})
        self.assertEqual((got, hits), (f'set {pw}={inbox.REDACTED} and {key}: "{inbox.REDACTED}", '
                                       f'token = {inbox.REDACTED}', 2))

    def test_short_env_values_and_plain_text_are_left_alone(self):
        text = "Run `npm test` before push; the store keeps ids as ints (see /home/x); a token is short."
        self.assertEqual(inbox.redact(text, DEFAULTS, environ={"API_TOKEN": "abc", "HOME": "/home/x"}), (text, 0))


class Write(TempRepo):
    def test_one_file_per_lesson_with_frontmatter(self):
        got = inbox.write(self.cfg, self.root, [self.lesson("Ids are ints in the store."),
                                                self.lesson("Keep CLI output plain", "convention", step="review-1")],
                          now=NOW, environ={})
        self.assertEqual([p.name for p in got["written"]], ["T-1-1.md", "T-1-2.md"])
        self.assertEqual((self.kd / "inbox" / "T-1-1.md").read_text(),
                         "---\nsource: T-1\nstep: implement\nkind: gotcha\ndate: 2025-12-11\n---\n"
                         "Ids are ints in the store\n")
        self.assertEqual([(x["file"], x["kind"], x["step"], x["source"], x["date"], x["text"])
                          for x in inbox.pending(self.cfg, self.root)],
                         [("T-1-1.md", "gotcha", "implement", "T-1", "2025-12-11", "Ids are ints in the store"),
                          ("T-1-2.md", "convention", "review-1", "T-1", "2025-12-11", "Keep CLI output plain")])

    def test_numbering_continues_after_existing_files(self):
        inbox.write(self.cfg, self.root, [self.lesson("first lesson about stores")], now=NOW, environ={})
        got = inbox.write(self.cfg, self.root, [self.lesson("second lesson about the cli")], now=NOW, environ={})
        self.assertEqual([p.name for p in got["written"]], ["T-1-2.md"])

    def test_near_duplicates_of_known_or_pending_lessons_are_skipped(self):
        kb.ensure_seeds(self.cfg, self.root)
        g = self.kd / "gotchas.md"
        g.write_text(g.read_text() + "- Ids are ints in the store (T-0)\n")
        inbox.write(self.cfg, self.root, [self.lesson("Run the linter before the tests")], now=NOW, environ={})
        got = inbox.write(self.cfg, self.root, [self.lesson("Ids are ints in the store."),
                                                self.lesson("run the linter before the tests!"),
                                                self.lesson("  ")], now=NOW, environ={})
        self.assertEqual((got["written"], got["skipped"]), ([], 3))

    def test_secrets_are_redacted_before_writing_and_logged(self):
        got = inbox.write(self.cfg, self.root, [self.lesson("auth with ghp_" + "z" * 36 + " in CI")],
                          now=NOW, environ={})
        self.assertEqual(got["redacted"], 1)
        self.assertIn(f"auth with {inbox.REDACTED} in CI", got["written"][0].read_text())
        self.assertNotIn("ghp_", got["written"][0].read_text())
        rows = read_jsonl(runs_dir(self.cfg) / inbox.LESSONS_LOG)
        self.assertEqual([(r["action"], r["source"], r["files"], r["redacted"]) for r in rows],
                         [("inbox", "T-1", ["T-1-1.md"], 1)])

    def test_render_lists_each_lesson_with_its_age(self):
        inbox.write(self.cfg, self.root, [self.lesson("Ids are ints in the store"),
                                          {"kind": "rule", "key": "retro", "step": "retro", "name": "retro-hints",
                                           "paths": ["todo/*.py"], "summary": "Return type hints", "text": "Add them."}],
                    now=NOW, environ={})
        self.assertEqual(inbox.render(inbox.pending(self.cfg, self.root), now=NOW + 3 * 86400).splitlines(), [
            "2 lessons waiting (`agent-kit kb promote <file> [--to gotchas|conventions|rules/<name>]` or `kb reject <file>`):",
            "- T-1-1.md  gotcha from T-1 (implement), 3 days old: Ids are ints in the store",
            "- retro-1.md  rule from retro (retro), 3 days old: Return type hints [todo/*.py]",
        ])
        self.assertEqual(inbox.render([], now=NOW), "inbox empty: no lessons waiting")


class Visible(TempRepo):
    """doctor and report show pending lessons."""

    def check(self, now):
        from agentkit import doctor
        [r] = doctor.check_inbox(doctor.Ctx(self.cfg, None, None, None, now=now))
        return r

    def test_doctor(self):
        from agentkit import doctor
        self.assertIn(doctor.check_inbox, doctor.CHECKS)
        self.assertEqual(self.check(NOW), {"name": "inbox", "ok": True, "warn": False, "hint": ""})
        inbox.write(self.cfg, self.root, [self.lesson("Ids are ints in the store")], now=NOW, environ={})
        inbox.write(self.cfg, self.root, [self.lesson("Never print in the cli", key="T-2")], now=NOW + 10 * 86400,
                    environ={})
        self.assertEqual(self.check(NOW + 12 * 86400)["hint"],
                         "2 lessons waiting for review (oldest 12 days): `agent-kit kb inbox`")
        r = self.check(NOW + 15 * 86400)
        self.assertEqual((r["warn"], r["hint"]), (True, "1 of 2 lessons waiting longer than 14 days (oldest 15 days, "
                                                        "T-1-1.md): `agent-kit kb inbox`, then promote or reject"))
        self.cfg["kb"]["inbox"] = False
        r = self.check(NOW + 15 * 86400)
        self.assertEqual((r["warn"], r["hint"]), (True, "1 of 2 lessons waiting longer than 14 days (oldest 15 days, "
                                                        "T-1-1.md): `agent-kit kb inbox`, then promote or reject; "
                                                        "kb.inbox is off: new lessons go straight into gotchas/conventions"))

    def test_report_footer(self):
        from agentkit import report
        self.assertEqual(report.inbox_line(self.cfg), "")
        inbox.write(self.cfg, self.root, [self.lesson("Ids are ints in the store"),
                                          self.lesson("Never print in the cli")], now=NOW, environ={})
        self.assertEqual(report.inbox_line(self.cfg, now=NOW + 3 * 86400),
                         "lessons: 2 waiting in .knowledge/inbox/ (oldest 3 days): `agent-kit kb inbox`")


class NeverInContext(TempRepo):
    def test_inbox_lessons_stay_out_of_the_index_and_context_pack(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / "store.py").write_text('"""Todo store: keeps items."""\ndef add():\n    pass\n')
        cfg = cfg_with(self.root, exclude=[], include_ext=[".py", ".md"])  # even with no kb.exclude
        inbox.write(cfg, self.root, [self.lesson("zebracorn store items must be frozen"),
                                     self.lesson("zebracorn rule for the store", "convention")], now=NOW, environ={})
        kb.update(cfg, self.root, use_llm=False)
        self.assertNotIn("inbox", (self.kd / "files.jsonl").read_text())
        pack = kb.context(cfg, self.root, "zebracorn store items")
        self.assertIn("store.py", pack)
        self.assertNotIn("zebracorn", pack)


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class GitRepo(TempRepo):
    """A repo whose inbox lessons came in committed (as they do after a ticket PR merges)."""

    def setUp(self):
        super().setUp()
        git(self.root, "init", "-q")
        git(self.root, "config", "user.email", "t@t")
        git(self.root, "config", "user.name", "t")
        (self.root / ".gitignore").write_text(".agent/runs/\n")
        kb.ensure_seeds(self.cfg, self.root)
        (self.kd / "rules").mkdir()
        (self.kd / "rules" / "store.md").write_text(kb.rule_text(
            {"paths": ["todo/*.py"], "summary": "Store rules", "text": "Keep the store sorted."}))
        inbox.write(self.cfg, self.root, [self.lesson("Ids are ints in the store"),
                                          self.lesson("Never print in the store module", "convention")],
                    now=NOW, environ={})
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "init")

    def clean(self):
        return git(self.root, "status", "--porcelain") == ""

    def only_digest_left(self):
        """#51: a rule promote refreshes rules-digest.md locally (generated, shipped by `kb publish`), never commits it."""
        return git(self.root, "status", "--porcelain") == "?? .knowledge/rules-digest.md\n" and \
            ".knowledge/rules-digest.md" not in git(self.root, "show", "--name-only", "--format=", "HEAD")

    def last_commit(self):
        return git(self.root, "log", "-1", "--format=%s", "--name-status").split()


class Promote(GitRepo):
    def test_a_gotcha_moves_into_gotchas_md_in_one_commit(self):
        msg = inbox.promote(self.cfg, self.root, "T-1-1.md", now=NOW)
        self.assertIn("- Ids are ints in the store (T-1)", (self.kd / "gotchas.md").read_text())
        self.assertFalse((self.kd / "inbox" / "T-1-1.md").exists())
        self.assertTrue(self.clean())
        self.assertEqual(self.last_commit(), ["chore(kb):", "promote", "lesson", "T-1-1.md", "to", "gotchas.md",
                                              "M", ".knowledge/gotchas.md", "D", ".knowledge/inbox/T-1-1.md"])
        self.assertIn("gotchas.md", msg)
        rows = read_jsonl(runs_dir(self.cfg) / inbox.LESSONS_LOG)
        self.assertEqual({k: rows[-1][k] for k in ("action", "file", "target", "source")},
                         {"action": "promote", "file": "T-1-1.md", "target": "gotchas.md", "source": "T-1"})

    def test_a_convention_goes_to_conventions_md_and_the_name_may_omit_md(self):
        inbox.promote(self.cfg, self.root, ".knowledge/inbox/T-1-2", now=NOW)
        self.assertIn("- Never print in the store module (T-1)", (self.kd / "conventions.md").read_text())
        self.assertTrue(self.clean())

    def test_to_an_existing_rule_file_appends_a_bullet(self):
        inbox.promote(self.cfg, self.root, "T-1-2.md", to="rules/store", now=NOW)
        rule = kb.parse_rule((self.kd / "rules" / "store.md").read_text(), "store")
        self.assertEqual((rule["paths"], rule["text"]),
                         (["todo/*.py"], "Keep the store sorted.\n\n- Never print in the store module (T-1)"))
        self.assertTrue(self.only_digest_left())

    def test_a_rule_lesson_becomes_its_own_rules_file(self):
        # retro leaves its lessons uncommitted in the working tree
        inbox.write(self.cfg, self.root, [{"kind": "rule", "key": "retro", "step": "retro", "name": "retro-hints",
                                           "paths": ["todo/*.py"], "summary": "Type hints: on every function",
                                           "text": "Add return type hints."}], now=NOW, environ={})
        inbox.promote(self.cfg, self.root, "retro-1.md", now=NOW)
        rule = kb.parse_rule((self.kd / "rules" / "retro-hints.md").read_text(), "retro-hints")
        self.assertEqual((rule["paths"], rule["summary"], rule["text"]),
                         (["todo/*.py"], "Type hints: on every function", "Add return type hints."))
        self.assertIn("Type hints: on every function", (self.kd / "rules-digest.md").read_text())
        self.assertTrue(self.only_digest_left())

    def test_refuses_when_the_target_has_uncommitted_changes(self):
        g = self.kd / "gotchas.md"
        g.write_text(g.read_text() + "- my own edit\n")
        with self.assertRaisesRegex(ValueError, "uncommitted changes"):
            inbox.promote(self.cfg, self.root, "T-1-1.md", now=NOW)
        self.assertTrue((self.kd / "inbox" / "T-1-1.md").exists())
        self.assertNotIn("Ids are ints", g.read_text())

    def test_an_uncommitted_draft_rule_stays_out_of_the_commit(self):
        # the digest is not committed any more (#51), so another rule file being edited is no reason to refuse
        (self.kd / "rules" / "draft.md").write_text(kb.rule_text({"paths": [], "summary": "Draft", "text": "x"}))
        inbox.promote(self.cfg, self.root, "T-1-2.md", to="rules/store", now=NOW)
        self.assertNotIn("draft.md", git(self.root, "show", "--name-only", "--format=", "HEAD"))
        self.assertIn("Draft", (self.kd / "rules-digest.md").read_text())

    def test_a_failed_commit_puts_everything_back(self):
        def run(cmd, **kw):
            if cmd[:2] == ["git", "commit"]:
                raise RuntimeError("command failed (1): git commit (pre-commit hook)")
            return sh(cmd, **kw)
        before = (self.kd / "gotchas.md").read_text()
        with self.assertRaisesRegex(RuntimeError, "pre-commit hook"):
            inbox.promote(self.cfg, self.root, "T-1-1.md", run=run, now=NOW)
        self.assertEqual((self.kd / "gotchas.md").read_text(), before)
        self.assertTrue((self.kd / "inbox" / "T-1-1.md").exists())
        self.assertTrue(self.clean())

    def test_an_edited_lesson_is_promoted_as_edited(self):
        f = self.kd / "inbox" / "T-1-1.md"
        f.write_text(f.read_text().replace("Ids are ints in the store", "Store ids are ints, never strings"))
        inbox.promote(self.cfg, self.root, "T-1-1.md", now=NOW)
        self.assertIn("- Store ids are ints, never strings (T-1)", (self.kd / "gotchas.md").read_text())
        self.assertTrue(self.clean())

    def test_a_missing_target_is_created_alone(self):
        git(self.root, "rm", "-q", ".knowledge/conventions.md", ".knowledge/gotchas.md")
        git(self.root, "commit", "-qm", "drop notes")
        inbox.promote(self.cfg, self.root, "T-1-2.md", now=NOW)
        self.assertEqual((self.kd / "conventions.md").read_text(),
                         kb.SEEDS["conventions.md"] + "- Never print in the store module (T-1)\n")
        self.assertFalse((self.kd / "gotchas.md").exists())
        self.assertTrue(self.clean())

    def test_other_staged_work_is_left_out_of_the_commit(self):
        (self.root / "app.py").write_text("x = 1\n")
        git(self.root, "add", "app.py")
        inbox.promote(self.cfg, self.root, "T-1-1.md", now=NOW)
        self.assertEqual(git(self.root, "status", "--porcelain"), "A  app.py\n")

    def test_unknown_file_or_target(self):
        with self.assertRaisesRegex(ValueError, "no lesson"):
            inbox.promote(self.cfg, self.root, "T-9-9.md", now=NOW)
        with self.assertRaisesRegex(ValueError, "no lesson"):
            inbox.promote(self.cfg, self.root, "../gotchas.md", now=NOW)
        with self.assertRaisesRegex(ValueError, "rules/nope.md does not exist"):
            inbox.promote(self.cfg, self.root, "T-1-1.md", to="rules/nope", now=NOW)
        with self.assertRaisesRegex(ValueError, "--to"):
            inbox.promote(self.cfg, self.root, "T-1-1.md", to="README", now=NOW)


class Reject(GitRepo):
    def test_a_committed_lesson_is_deleted_in_one_commit(self):
        inbox.reject(self.cfg, self.root, "T-1-1.md", now=NOW)
        self.assertFalse((self.kd / "inbox" / "T-1-1.md").exists())
        self.assertTrue(self.clean())
        self.assertEqual(self.last_commit(), ["chore(kb):", "reject", "lesson", "T-1-1.md",
                                              "D", ".knowledge/inbox/T-1-1.md"])
        self.assertEqual(read_jsonl(runs_dir(self.cfg) / inbox.LESSONS_LOG)[-1]["action"], "reject")

    def test_an_uncommitted_lesson_is_just_deleted(self):
        inbox.write(self.cfg, self.root, [self.lesson("brand new lesson", key="retro")], now=NOW, environ={})
        head = git(self.root, "rev-parse", "HEAD")
        inbox.reject(self.cfg, self.root, "retro-1.md", now=NOW)
        self.assertTrue(self.clean())
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), head)


class Ship(unittest.TestCase):
    """Loop._ship: lessons from implement and review go to the inbox, committed with the PR."""

    def setUp(self):
        from test_failure_states import Repo  # the bare-origin repo and fake tracker of #46
        self.h = Repo("run")
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        self.h.change = True

    def ship(self, **kbc):
        from agentkit.loop import Loop, Run
        self.h.cfg["kb"].update(kbc)
        lp = Loop(self.h.cfg, claude=self.h.claude, tracker=self.h.tr,
                  environ={"PATH": "/usr/bin:/bin", "DEPLOY_TOKEN": FAKE_SECRET})
        lp.tr.find_pr = lambda b: None
        lp.tr.create_pr = lambda *a, **k: "https://github.com/o/r/pull/9"
        run, issue = Run(self.h.cfg, 7), {**self.h.tr.issue, "key": "E1-07"}
        ws = lp.workspace(run, issue)
        (ws / "app.py").write_text("x = 2\n")
        run.set(reviews=[{"pass": False, "findings": [], "criteria": [], "lessons": [{"kind": "convention", "text": "No globals in app.py"}]},
                         {"pass": True, "findings": [], "criteria": [], "lessons": [{"kind": "gotcha", "text": "Deploy needs hunter2-very-secret"}]}])
        impl = {"summary": "s", "lessons": ["Ids are ints in the store", "auth with ghp_" + "z" * 36]}
        with redirect_stderr(io.StringIO()) as err:
            lp._ship(run, ws, issue, impl, None)
        self.log = err.getvalue()
        return ws, Run(self.h.cfg, 7)

    def test_lessons_land_only_in_the_inbox(self):
        ws, run = self.ship()
        kd = ws / ".knowledge"
        got = [(x["file"], x["kind"], x["step"], x["text"]) for x in inbox.pending(self.h.cfg, ws)]
        self.assertEqual(got, [("E1-07-1.md", "gotcha", "implement", "Ids are ints in the store"),
                               ("E1-07-2.md", "gotcha", "implement", f"auth with {inbox.REDACTED}"),
                               ("E1-07-3.md", "convention", "review-1", "No globals in app.py"),
                               ("E1-07-4.md", "gotcha", "review-2", f"Deploy needs {inbox.REDACTED}")])
        self.assertNotIn("E1-07", (kd / "gotchas.md").read_text() + (kd / "conventions.md").read_text())
        self.assertNotIn("Lessons", (kd / "tickets" / "E1-07.md").read_text())
        self.assertIn(".knowledge/inbox/E1-07-4.md", git(ws, "show", "--name-only", "--format=", "HEAD"))
        self.assertEqual(git(ws, "status", "--porcelain"), "")
        self.assertEqual({k: run["lessons"][k] for k in ("mode", "written", "skipped", "redacted")},
                         {"mode": "inbox", "written": 4, "skipped": 0, "redacted": 2})
        self.assertIn("redacted 2 secret-like strings", self.log)
        from agentkit import report
        self.assertEqual(report.lessons_lines(run.s), [
            "## lessons", "4 to .knowledge/inbox/ (E1-07-1.md, E1-07-2.md, E1-07-3.md, E1-07-4.md); "
            "2 secret-like strings redacted"])
        self.assertIn("## lessons", report.run_lines(run.s))

    def test_inbox_off_writes_straight_to_gotchas_and_conventions_still_redacted(self):
        ws, run = self.ship(inbox=False)
        kd = ws / ".knowledge"
        self.assertFalse((kd / "inbox").exists())
        gotchas = (kd / "gotchas.md").read_text()
        self.assertIn("- Ids are ints in the store (E1-07)", gotchas)
        self.assertIn(f"- Deploy needs {inbox.REDACTED} (E1-07)", gotchas)
        self.assertNotIn("hunter2", gotchas)
        self.assertIn("- No globals in app.py (E1-07)", (kd / "conventions.md").read_text())
        self.assertIn("## Lessons", (kd / "tickets" / "E1-07.md").read_text())
        self.assertEqual({k: run["lessons"][k] for k in ("mode", "written", "redacted")},
                         {"mode": "direct", "written": 4, "redacted": 2})
        from agentkit import report
        self.assertEqual(report.lessons_lines(run.s), [
            "## lessons", "4 added to gotchas/conventions (kb.inbox off); 2 secret-like strings redacted"])


if __name__ == "__main__":
    unittest.main()
