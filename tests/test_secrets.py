"""Secrets stay out of agent sessions and gates (#42). Tests inject the environment, except where
os.environ itself is the behaviour under test."""
import copy
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import agentenv, doctor, gates, llm  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402
from agentkit.loop import Loop  # noqa: E402

ENV = {"PATH": "/bin", "HOME": "/h", "GH_TOKEN": "g", "GITHUB_TOKEN": "g2", "NPM_TOKEN": "n",
       "STRIPE_SECRET_KEY": "s", "DB_PASSWORD": "p", "AWS_PROFILE": "x", "OPENAI_API_KEY": "o",
       "GOOGLE_APPLICATION_CREDENTIALS": "/c.json", "ANTHROPIC_API_KEY": "a", "CLAUDE_CODE_OAUTH_TOKEN": "c",
       "CLAUDE_CONFIG_DIR": "/cc", "LANG": "C"}


def cfg(**over):
    c = copy.deepcopy(DEFAULTS)
    c["_root"] = "/repo"
    for path, v in over.items():
        section, key = path.split("__")
        c[section][key] = v
    return c


class NoTracker:
    """Any tracker call fails the test: a refused run must stop before it touches the tracker."""

    def __getattr__(self, name):
        raise AssertionError(f"tracker.{name} called")


class AgentEnv(unittest.TestCase):
    def test_strips_secret_names_keeps_the_rest_and_claude_auth(self):
        env = agentenv.agent_env(cfg(), ENV)
        self.assertEqual(sorted(env), ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR",
                                       "HOME", "LANG", "PATH"])

    def test_pass_env_brings_a_name_back(self):
        env = agentenv.agent_env(cfg(workspace__pass_env=["NPM_TOKEN", "AWS_*"]), ENV)
        self.assertEqual((env["NPM_TOKEN"], env["AWS_PROFILE"]), ("n", "x"))
        self.assertNotIn("GH_TOKEN", env)

    def test_stripped_names_never_values(self):
        self.assertEqual(agentenv.stripped_names(cfg(), ENV),
                         ["AWS_PROFILE", "DB_PASSWORD", "GH_TOKEN", "GITHUB_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS",
                          "NPM_TOKEN", "OPENAI_API_KEY", "STRIPE_SECRET_KEY"])

    def test_cfg_none_uses_the_defaults(self):
        self.assertNotIn("GH_TOKEN", agentenv.agent_env(None, ENV))


class GateEnv(unittest.TestCase):
    def test_workspace_env_expands_vars_and_placeholders_over_the_scrubbed_env(self):
        c = cfg(workspace__env={"DB_URL": "pg://u:${DB_PASSWORD}@{repo_name}/${HOME}x", "MODE": "test"})
        env = agentenv.gate_env(c, ENV)
        self.assertEqual((env["DB_URL"], env["MODE"]), ("pg://u:p@repo//hx", "test"))
        self.assertNotIn("DB_PASSWORD", env)
        self.assertNotIn("GH_TOKEN", env)

    def test_missing_var_is_a_clear_error(self):
        with self.assertRaises(ValueError) as e:
            agentenv.gate_env(cfg(workspace__env={"DB_URL": "pg://${NOPE}"}), ENV)
        self.assertIn("workspace.env.DB_URL", str(e.exception))
        self.assertIn("${NOPE}", str(e.exception))

    def test_the_driver_errors_although_the_key_is_exported(self):
        with self.assertRaises(ValueError):
            agentenv.gate_env(cfg(workspace__env={"DB_URL": "pg://${NOPE}"}), {**ENV, "DB_URL": "old"})

    def test_inside_a_session_the_value_the_driver_expanded_is_kept(self):
        c = cfg(workspace__env={"DB_URL": "pg://u:${DB_PASSWORD}@db"})
        session = agentenv.session_env(c, ENV)
        self.assertNotIn("DB_PASSWORD", session)
        self.assertEqual(agentenv.gate_env(c, session)["DB_URL"], "pg://u:p@db")

    def test_a_gate_command_does_not_see_the_secret(self):
        c = cfg()
        c["gates"] = [{"name": "env", "cmd": f"{sys.executable} -c 'import os, sys; "
                                             f"sys.exit(1 if \"GH_TOKEN\" in os.environ else 0)'"}]
        with mock.patch.dict(os.environ, {"GH_TOKEN": "t"}):  # gates.run starts from the real environment
            self.assertTrue(gates.run(c, ".")["ok"])
            c["workspace"]["pass_env"] = ["GH_TOKEN"]
            self.assertFalse(gates.run(c, ".")["ok"])


FAKE = """#!{py}
import json, os, sys
sys.stdin.read()
names = sorted(k for k in os.environ if k in ("GH_TOKEN", "MODE"))
r = {{"type": "result", "is_error": False, "result": names, "total_cost_usd": 0, "num_turns": 1}}
print(json.dumps(r))
"""


class ClaudeEnv(unittest.TestCase):
    """llm.claude runs `claude` with the env it is given; without one, with the default scrub."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        fake = Path(self.tmp.name) / "claude"
        fake.write_text(FAKE.format(py=sys.executable))
        fake.chmod(0o755)
        self.path = f"{self.tmp.name}:{os.environ['PATH']}"

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, **kw):
        return llm.claude("p", cwd=self.tmp.name, step="t", **kw)[0]

    def test_given_env_is_used(self):
        self.assertEqual(self.call(env={"PATH": self.path, "MODE": "x", "GH_TOKEN": "t"}), ["GH_TOKEN", "MODE"])

    def test_stream_mode_too(self):
        log = Path(self.tmp.name) / "s.jsonl"
        self.assertEqual(self.call(stream_log=log, env={"PATH": self.path, "MODE": "x"}), ["MODE"])

    def test_no_env_scrubs_the_driver_env(self):
        with mock.patch.dict(os.environ, {"PATH": self.path, "GH_TOKEN": "t", "MODE": "x"}):
            self.assertEqual(self.call(), ["MODE"])


class Refusal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = cfg(workspace__env={"DB_URL": "pg://${NOPE_42}"})
        self.cfg.update(_root=self.tmp.name, _configured=True)

    def call(self, fn):
        err = io.StringIO()
        with redirect_stderr(err):
            code = fn(Loop(self.cfg, claude=None, tracker=NoTracker(), environ=ENV))
        return code, err.getvalue()

    def test_run_refuses_a_missing_var(self):
        code, err = self.call(lambda lp: lp.run())
        self.assertEqual(code, 2)
        self.assertIn("${NOPE_42}", err)

    def test_address_refuses_a_missing_var(self):
        code, err = self.call(lambda lp: lp.address_now(1))
        self.assertEqual(code, 2)
        self.assertIn("${NOPE_42}", err)

    def test_dry_run_lists_the_stripped_names(self):
        self.cfg["workspace"]["env"] = {}
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaisesRegex(AssertionError, "tracker"):  # not refused
            Loop(self.cfg, claude=None, tracker=NoTracker(), environ=ENV).run(dry=True)
        self.assertIn("GH_TOKEN", err.getvalue())


class DoctorCheck(unittest.TestCase):
    def check(self, c):
        return doctor.check_secrets(doctor.Ctx(c, None, None, None, environ=ENV))[0]

    def test_ok_lists_the_stripped_names_never_values(self):
        r = self.check(cfg())
        self.assertTrue(r["ok"])
        self.assertFalse(r["warn"])
        self.assertIn("GH_TOKEN", r["hint"])
        self.assertNotIn("g2", r["hint"])

    def test_missing_var_fails(self):
        r = self.check(cfg(workspace__env={"DB_URL": "${NOPE}"}))
        self.assertFalse(r["ok"])
        self.assertIn("${NOPE}", r["hint"])

    def test_literal_secret_like_value_warns(self):
        r = self.check(cfg(workspace__env={"API_KEY": "sk-123", "DB_PASSWORD": "${DB_PASSWORD}", "MODE": "x",
                                           "DB_SECRET_X": "hunter2${HOME}"}))
        self.assertTrue(r["warn"])
        warned = r["hint"].split(" holds")[0]
        self.assertIn("API_KEY", warned)
        self.assertIn("DB_SECRET_X", warned)
        self.assertNotIn("DB_PASSWORD", warned)
        self.assertNotIn("sk-123", r["hint"])

    def test_ok_line_shows_its_note(self):
        self.assertIn("OK   secrets -> ", doctor.render([self.check(cfg())]))


if __name__ == "__main__":
    unittest.main()
