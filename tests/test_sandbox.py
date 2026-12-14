"""Offline checks for sandbox/issues.json: references resolve and blockers parse as intended."""
import copy
import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentkit.config import DEFAULTS  # noqa: E402
from agentkit.tracker import GitHub  # noqa: E402

spec = importlib.util.spec_from_file_location("reset", ROOT / "sandbox" / "reset.py")
reset = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reset)


class SandboxTickets(unittest.TestCase):
    def setUp(self):
        self.tickets = json.loads((ROOT / "sandbox" / "issues.json").read_text())
        cfg = copy.deepcopy(DEFAULTS)
        cfg["_root"] = "."
        self.tr = GitHub(cfg)

    def test_blockers_resolve_to_earlier_tickets(self):
        numbers = {}
        got = {}
        for idx, t in enumerate(self.tickets, start=1):
            n = 100 + idx  # fake issue numbers, as after previous resets
            body = reset.render(t["body"], numbers)  # raises if it points forward
            numbers[idx] = n
            got[idx] = self.tr.blockers({"number": n, "body": body})
        self.assertEqual(got[1], [])
        self.assertEqual(got[2], [101])
        self.assertEqual(got[3], [102])
        self.assertEqual(got[5], [])

    def test_render_rejects_forward_reference(self):
        with self.assertRaises(ValueError):
            reset.render("## Blocked by\n- {#3}", {1: 101})

    def test_every_ticket_has_probe(self):
        for t in self.tickets:
            self.assertTrue(t.get("probe"), t["title"])


class StaleTickets(unittest.TestCase):
    """#48: one ticket names a file the seed history deleted, one has a `Check:` that already passes."""

    def setUp(self):
        self.tickets = {t["title"]: t for t in json.loads((ROOT / "sandbox" / "issues.json").read_text())}
        self.cfg = copy.deepcopy(DEFAULTS)
        seed = json.loads((ROOT / "sandbox" / "seed" / ".agent" / "config.json").read_text())
        self.cfg["implement"]["allow_bash"] = seed["implement"]["allow_bash"]
        self.cfg["gates"] = seed["gates"]

    def test_deleted_file_ticket_names_the_file_reset_deletes(self):
        from agentkit import stale
        t = self.tickets["Fix the CSV export header"]
        self.assertTrue(t["ready"])
        self.assertIn(reset.DELETED, stale.named(t["body"]))
        self.assertFalse((ROOT / "sandbox" / "seed" / reset.DELETED).exists())

    def test_check_ticket_has_an_allowed_check_that_passes_on_the_seed(self):
        import subprocess
        from agentkit import allowlist, stale
        t = self.tickets["Make `done` mark a task as done"]
        [cmd] = stale.check_commands(t["body"])
        self.assertEqual(allowlist.refuses(self.cfg, cmd), "")
        import os
        r = subprocess.run(cmd.split(), cwd=ROOT / "sandbox" / "seed", capture_output=True,
                           env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(r.returncode, 0)

    def test_acceptance_check_ticket_has_an_allowed_check_that_fails_on_the_seed(self):
        import os
        import subprocess
        from agentkit import allowlist, refine, stale
        t = self.tickets["Add a `count` command"]
        self.assertTrue(t["ready"])
        [cmd] = stale.check_commands(t["body"])
        self.assertEqual(allowlist.refuses(self.cfg, cmd), "")
        self.assertEqual(refine.check_lines(t["body"], lambda c: allowlist.refuses(self.cfg, c)), [])
        r = subprocess.run(cmd.split(), cwd=ROOT / "sandbox" / "seed", capture_output=True,
                           env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertNotIn(r.returncode, (0, 126, 127))  # fails on main: the work is still to do, not stale


class SafeDelete(unittest.TestCase):
    def test_guard(self):
        import subprocess
        import tempfile
        slug = "me/agent-kit-sandbox"
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            reset.check_safe_dir(tmp / "missing", slug)  # nothing to delete: ok
            (tmp / "empty").mkdir()
            reset.check_safe_dir(tmp / "empty", slug)
            plain = tmp / "plain"
            plain.mkdir()
            (plain / "f").write_text("x")
            with self.assertRaises(SystemExit):
                reset.check_safe_dir(plain, slug)
            outer = tmp / "outer"  # a real project with the sandbox name as a subfolder
            (outer / "agent-kit-sandbox").mkdir(parents=True)
            (outer / "agent-kit-sandbox" / "f").write_text("x")
            subprocess.run(["git", "init", "-q", str(outer)], check=True)
            subprocess.run(["git", "-C", str(outer), "remote", "add", "origin",
                            "https://github.com/me/agent-kit-sandbox-not.git"], check=True)
            with self.assertRaises(SystemExit):
                reset.check_safe_dir(outer / "agent-kit-sandbox", slug)
            clone = tmp / "clone"
            subprocess.run(["git", "init", "-q", str(clone)], check=True)
            (clone / "f").write_text("x")
            subprocess.run(["git", "-C", str(clone), "remote", "add", "origin",
                            f"https://github.com/{slug}.git"], check=True)
            reset.check_safe_dir(clone, slug)  # the sandbox clone itself: ok
