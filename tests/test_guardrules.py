"""guardrules: a Bash command normalised before the guard's deny rules match it."""
import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import guardrules  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402


def cfg():
    return copy.deepcopy(DEFAULTS)


class Normalise(unittest.TestCase):
    def test_splits_on_chaining_and_pipes(self):
        self.assertEqual(guardrules.normalise("make a; git status && ls || echo x | wc -l"),
                         ["make a", "git status", "ls", "echo x", "wc -l"])

    def test_strips_quotes_and_expands_ifs(self):
        self.assertEqual(guardrules.normalise('g"it" p\'ush\''), ["git push"])
        self.assertEqual(guardrules.normalise("git${IFS}push$IFS--force"), ["git push --force"])

    def test_drops_git_global_options(self):
        self.assertEqual(guardrules.normalise("git -c core.x=y -C ../other --no-pager push"), ["git push"])
        self.assertEqual(guardrules.normalise("git --work-tree /x --namespace n -p --git-dir=.g push"), ["git push"])

    def test_a_quoted_argument_stays_one_word(self):
        self.assertEqual(guardrules.normalise('grep -rn "git push; x" README.md'), ["grep -rn git_push;_x README.md"])
        self.assertEqual(guardrules.normalise("git -ccore.x=y -C.. push"), ["git push"])


class DenyHit(unittest.TestCase):
    def test_bypass_forms_hit_git_push(self):
        for cmd in ("git -c x=y push", 'g"it" push', "git --no-pager push", "git --bare push", "git --work-tree=. push", "git${IFS}push", "git$IFS'push'", "ls && git -C .. push",
                    "echo hi; 'git' push origin"):
            self.assertTrue(guardrules.deny_hit(cfg(), cmd), cmd)

    def test_ordinary_commands_pass(self):
        for cmd in ("git status", "curl a | grep b; ./build.sh", "git log --oneline -5", 'echo "push it"'):
            self.assertEqual(guardrules.deny_hit(cfg(), cmd), None, cmd)


class DefaultRules(unittest.TestCase):
    def test_new_rules_block(self):
        for cmd in ("git push --force", "git push -f origin main", "git push origin +main", "git push --force-with-lease",
                    "git commit --no-verify -m x", "HUSKY=0 git commit -m x", "git -c core.hooksPath=/dev/null commit",
                    "git config core.hooksPath .x", "cat ~/.ssh/id_rsa", "ls $HOME/.aws", "cp x /Users/me/.claude/settings.json",
                    "echo K=v > .env", "echo K=v >> config/.env.local", "git commit -n -m x", "git commit -anm x",
                    "sed -i s/a/b/ .env", "sed -i.bak -e s/a/b/ config/.env.local", "printenv | tee .env", "cp /tmp/x .env.production"):
            self.assertTrue(guardrules.deny_hit(cfg(), cmd), cmd)

    def test_legitimate_commands_pass(self):
        for cmd in ("git commit -m 'verify the push'", 'grep -rn "git push" README.md', "git commit -m 'see HUSKY=0 docs'",
                    "git commit --amend -m x", "sed -i s/a/b/ src/env.py", "sed -n 1p .env.example", "cat .env.example", "grep -r ssh src/", "ls ~/projects",
                    "cp .env.example docs/env.md", "python3 -m unittest -f", "git fetch origin +refs/x"):
            self.assertEqual(guardrules.deny_hit(cfg(), cmd), None, cmd)


class TestRules(unittest.TestCase):
    def test_new_skip_markers_count(self):
        for new in ("it.only('x', f)", "describe.skip('x')", "test.skip('x')", "@pytest.mark.skip\ndef test_x(): pass",
                    "@unittest.skip('slow')", "@pytest.mark.skipif(True, reason='x')", "xit('x')"):
            self.assertTrue(guardrules.skip_added("", new), new)

    def test_markers_already_there_or_removed_do_not(self):
        self.assertFalse(guardrules.skip_added("@unittest.skip('a')\n", "@unittest.skip('a')\ndef test_b(): pass"))
        self.assertFalse(guardrules.skip_added("it.only('x')", "it('x')"))
        self.assertFalse(guardrules.skip_added("", "def test_skip_list(): assert skip(1)"))

    def test_deleting_a_test_file_is_denied(self):
        for cmd in ("rm tests/test_cli.py", "git rm -q src/app.test.ts", "rm -f ./tests/helpers.py", "unlink pkg/x_test.go",
                    "mv tests/test_a.py /tmp/x", "git mv tests/test_a.py old.py"):
            self.assertTrue(guardrules.deny_hit(cfg(), cmd), cmd)

    def test_other_deletions_pass(self):
        for cmd in ("rm -rf build/", "git rm src/old.py", "cat tests/test_cli.py", "mv tests/test_a.py tests/test_b.py",
                    "git mv tests/test_a.py tests/unit/", "mv src/a.py src/b.py"):
            self.assertEqual(guardrules.deny_hit(cfg(), cmd), None, cmd)


class ProjectRules(unittest.TestCase):
    """A project config adds guard rules; it never removes the defaults."""

    def load(self, guard):
        import json
        import subprocess
        import tempfile
        from agentkit import config
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        subprocess.run(["git", "init", "-q", tmp.name], check=True)
        (Path(tmp.name) / ".agent").mkdir()
        (Path(tmp.name) / ".agent" / "config.json").write_text(json.dumps({"gates": [], "guard": guard}))
        return config.load(tmp.name)

    def test_extra_rules_add_to_the_defaults(self):
        c = self.load({"extra_deny_bash": [r"\bnpm publish\b"], "extra_protected": ["secrets/**"]})
        self.assertTrue(guardrules.deny_hit(c, "npm publish"))
        self.assertTrue(guardrules.deny_hit(c, "git push"))
        self.assertIn("secrets/**", c["guard"]["protected"])
        self.assertIn(".git/**", c["guard"]["protected"])

    def test_old_keys_add_instead_of_replacing(self):
        c = self.load({"deny_bash": [r"\bnpm publish\b"], "protected": ["secrets/**"]})
        self.assertTrue(guardrules.deny_hit(c, "npm publish"))
        self.assertTrue(guardrules.deny_hit(c, "git push"))
        self.assertEqual(c["guard"]["protected"][-1], "secrets/**")
        self.assertIn(".agent/**", c["guard"]["protected"])
        self.assertEqual(sorted(c["guard"]["_old_keys"]), ["deny_bash", "protected"])

    def test_empty_lists_remove_nothing(self):
        c = self.load({"deny_bash": [], "protected": [], "extra_deny_bash": []})
        self.assertTrue(guardrules.deny_hit(c, "git push"))
        self.assertIn(".claude/**", c["guard"]["protected"])


if __name__ == "__main__":
    unittest.main()
