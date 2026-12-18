"""The installable package: prompts ship inside agentkit/, and nothing reads files from the clone."""
import copy
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import loop, perspectives, untrusted, util  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402
from fake_tracker import FakeTrackerBase  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "agentkit"


class PackageTest(unittest.TestCase):
    def test_prompts_live_in_the_package(self):
        self.assertEqual(util.PROMPTS_DIR, PKG / "prompts")
        self.assertTrue(sorted(util.PROMPTS_DIR.glob("*.md")))
        self.assertFalse((ROOT / "prompts").exists())

    def test_pyproject_ships_the_prompts(self):
        text = (ROOT / "pyproject.toml").read_text()
        self.assertRegex(text, r'agentkit\s*=\s*\[\s*"prompts/\*\.md"\s*\]')

    def test_every_prompt_loads_from_the_package(self):
        for f in util.PROMPTS_DIR.glob("*.md"):
            self.assertTrue(loop.prompt(f.stem))
        self.assertIn("data", untrusted.PREAMBLE)
        self.assertTrue(perspectives.focus("security", ROOT))

    def test_no_module_reads_from_the_clone(self):
        for f in PKG.glob("*.py"):  # util.PROMPTS_DIR is the one path to kit files, inside the package
            text = f.read_text()
            self.assertNotIn("KIT_DIR", text, f.name)
            if f.name != "util.py":
                self.assertIsNone(re.search(r'/ "(prompts|bin)"', text), f.name)

    def test_runs_as_a_module(self):
        p = subprocess.run([sys.executable, "-m", "agentkit", "--help"], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("agent-kit", p.stdout)

    def test_parallel_children_run_the_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {**copy.deepcopy(DEFAULTS), "_root": tmp}
            lp = loop.Loop(cfg, tracker=FakeTrackerBase())
            self.assertEqual(lp.child_cmd(7), [sys.executable, "-m", "agentkit", "run", "--ticket", "7"])


if __name__ == "__main__":
    unittest.main()
