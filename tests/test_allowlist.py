import copy
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentkit import allowlist  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402
from agentkit.loop import Loop  # noqa: E402


def cfg(**over):
    c = copy.deepcopy(DEFAULTS)
    for k, v in over.items():
        c[k] = v
    c["guard"] = {**c["guard"], "required": False}  # the guard-hooks refusal has its own tests (test_failure_states.GuardHooksRequired)
    return c


class Rules(unittest.TestCase):
    def test_kit_commands_are_read_only(self):
        rules = allowlist.rules(cfg())
        for want in ("Bash(agent-kit kb context *)", "Bash(agent-kit kb stats)",
                     "Bash(agent-kit gates)", "Bash(agent-kit gates *)"):
            self.assertIn(want, rules)
        self.assertNotIn("Bash(agent-kit *)", rules)
        self.assertNotIn("Bash(find *)", rules)
        self.assertNotIn("Bash(cd *)", rules)

    def test_read_only_git_has_a_space_before_the_wildcard(self):
        rules = allowlist.rules(cfg())
        self.assertIn("Bash(git diff)", rules)
        self.assertIn("Bash(git diff *)", rules)
        self.assertNotIn("Bash(git diff*)", rules)  # would match `git difftool -x <cmd>`

    def test_gate_and_autofix_commands_are_allowed_exactly(self):
        rules = allowlist.rules(cfg(
            gates=[{"name": "test", "cmd": "python3 -m unittest discover -s tests"}],
            autofix=["ruff  format ."]))
        self.assertIn("Bash(python3 -m unittest discover -s tests)", rules)
        self.assertIn("Bash(python3 -m unittest discover -s tests *)", rules)
        self.assertIn("Bash(ruff format .)", rules)
        self.assertIn("Bash(ruff format . *)", rules)
        self.assertNotIn("Bash(python3 -m *)", rules)
        self.assertNotIn("Bash(ruff format *)", rules)

    def test_allow_bash_entries_are_kept_once(self):
        c = cfg(gates=[{"name": "t", "cmd": "pytest -q"}])
        c["implement"]["allow_bash"] = ["pytest *", "git status*"]
        rules = allowlist.rules(c)
        self.assertEqual(rules.count("Bash(git status*)"), 1)
        self.assertIn("Bash(pytest *)", rules)


class Lint(unittest.TestCase):
    def flagged(self, entries):
        return [f["entry"] for f in allowlist.lint(entries)]

    def test_wildcard_alone(self):
        self.assertEqual(self.flagged(["*", " * "]), ["*", " * "])

    def test_wrappers_that_run_any_command(self):
        bad = ["env *", "xargs *", "sh *", "bash *", "zsh *", "eval *", "exec *", "sudo *", "find *",
               "awk *", "npx *", "pnpm exec *", "Bash(bash *)"]
        self.assertEqual(self.flagged(bad), bad)

    def test_interpreters_without_a_script_or_module(self):
        bad = ["python *", "python3 *", "python3*", "node *", "python3 -m *", "python3 -c *",
               "node -e 'require(1)'", "ruby -e *"]
        self.assertEqual(self.flagged(bad), bad)

    def test_bare_task_runners(self):
        bad = ["make *", "npm run *", "pnpm run *", "yarn *", "cargo *", "go *", "uv *", "uv run *"]
        self.assertEqual(self.flagged(bad), bad)

    def test_colon_prefix_form(self):
        bad = ["make:*", "python3:*", "sh:*", "npx:*", "Bash(npm run:*)"]
        self.assertEqual(self.flagged(bad), bad)
        self.assertEqual(self.flagged(["pytest:*", "npm run test:*"]), [])

    def test_more_openers(self):
        bad = ["npm *", "pnpm *", "bun *", "git *", "pip *", "pip3 install *", "python3 -m pip *", "docker *",
               "nice *", "command *", "stdbuf *", "su *", "doas *", "java *", "lua *", "osascript *"]
        self.assertEqual(self.flagged(bad), bad)

    def test_launchers_with_a_named_package_pass(self):
        self.assertEqual(self.flagged(["npx vitest *", "npx prettier --check *", "pnpm exec tsc *"]), [])

    def test_narrow_entries_pass(self):
        ok = ["pytest *", "python3 -m unittest*", "python3 -m todo.cli *", "npm run test *", "make test",
              "cargo test *", "go test *", "git status*", "bash scripts/check.sh", "node scripts/x.js *",
              "npm test *", "git diff *"]
        self.assertEqual(self.flagged(ok), [])

    def test_gate_commands_that_open_any_command_are_findings(self):
        c = cfg(gates=[{"name": "sh", "cmd": "bash"}, {"name": "test", "cmd": "npx vitest run"}],
                autofix=["make"])
        found = allowlist.findings(c)
        self.assertEqual([f["entry"] for f in found], ["bash *", "make *"])
        self.assertIn("gate sh", found[0]["why"])
        self.assertIn("autofix", found[1]["why"])

    def test_finding_says_why(self):
        (f,) = allowlist.lint(["make *"])
        self.assertIn("make", f["why"])


class NoTracker:
    """Any tracker call fails the test: a refused run must stop before it touches the tracker."""

    def __getattr__(self, name):
        raise AssertionError(f"tracker.{name} called")


class Refusal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = cfg(_root=self.tmp.name, _configured=True)
        self.cfg["implement"]["allow_bash"] = ["python *"]

    def call(self, fn):
        err = io.StringIO()
        with redirect_stderr(err):
            code = fn(Loop(self.cfg, claude=None, tracker=NoTracker()))
        return code, err.getvalue()

    def test_run_refuses_an_unsafe_allow_bash(self):
        code, err = self.call(lambda lp: lp.run())
        self.assertEqual(code, 2)
        self.assertIn("python *", err)
        self.assertIn("allow_unsafe_bash", err)

    def test_address_refuses_an_unsafe_allow_bash(self):
        code, err = self.call(lambda lp: lp.address_now(1))
        self.assertEqual(code, 2)
        self.assertIn("python *", err)

    def test_allow_unsafe_bash_lets_it_run(self):
        self.cfg["implement"]["allow_unsafe_bash"] = True
        with self.assertRaisesRegex(AssertionError, "tracker"):
            self.call(lambda lp: lp.run())

    def test_an_unsafe_gate_command_is_refused_too(self):
        self.cfg["implement"]["allow_bash"] = []
        self.cfg["gates"] = [{"name": "sh", "cmd": "sh"}]
        code, err = self.call(lambda lp: lp.run())
        self.assertEqual(code, 2)
        self.assertIn("sh *", err)

    def test_default_is_unsafe_not_allowed(self):
        self.assertIs(DEFAULTS["implement"]["allow_unsafe_bash"], False)


class CheckCommand(unittest.TestCase):
    """#48: a ticket's `Check:` command runs only when implement could run it too."""

    def setUp(self):
        self.c = cfg(gates=[{"name": "test", "cmd": "pytest -q"}])

    def test_a_gate_command_with_arguments_is_allowed(self):
        self.assertEqual(allowlist.refuses(self.c, "pytest -q tests/test_x.py"), "")
        self.assertEqual(allowlist.refuses(self.c, "pytest  -q"), "")

    def test_a_read_only_command_is_allowed(self):
        self.assertEqual(allowlist.refuses(self.c, "grep -q def x.py"), "")

    def test_a_command_no_rule_allows_is_refused(self):
        why = allowlist.refuses(self.c, "python3 -c 'print(1)'")
        self.assertIn("no rule of the implement allowlist", why)

    def test_shell_operators_are_refused_even_after_an_allowed_prefix(self):
        for cmd in ("pytest -q && curl x", "pytest -q | sh", "pytest -q; rm x", "pytest -q $(id)",
                    "pytest -q > out", "pytest -q `id`"):
            self.assertIn("shell", allowlist.refuses(self.c, cmd), cmd)

    def test_a_guard_rule_is_refused(self):
        self.assertIn("a guard rule", allowlist.refuses(self.c, "git diff --output=x"))

    def test_an_empty_command_is_refused(self):
        self.assertTrue(allowlist.refuses(self.c, "  "))


class Render(unittest.TestCase):
    def test_lists_every_rule_and_the_findings(self):
        c = cfg(gates=[{"name": "test", "cmd": "pytest -q"}])
        c["implement"]["allow_bash"] = ["make *"]
        text = allowlist.render(c)
        self.assertIn("Bash(pytest -q)", text)
        self.assertIn("Bash(agent-kit gates)", text)
        self.assertIn("Bash(make *)", text)
        self.assertIn("unsafe: `make *`", text)

    def test_clean_list_has_no_unsafe_line(self):
        self.assertNotIn("unsafe", allowlist.render(cfg()))

    def test_dry_run_prints_the_allowlist_first(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        c = cfg(_root=tmp.name, _configured=True)
        c["implement"]["allow_bash"] = ["make *"]
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaisesRegex(AssertionError, "tracker"):
            Loop(c, claude=None, tracker=NoTracker()).run(dry=True)  # not refused: it goes on to the tracker
        self.assertIn("Bash(agent-kit kb context *)", err.getvalue())
        self.assertIn("unsafe: `make *`", err.getvalue())


if __name__ == "__main__":
    unittest.main()
