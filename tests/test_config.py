"""config.load: a config whose sections have the wrong JSON type stops with one clear error, never a crash later."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import config  # noqa: E402


class Shape(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        subprocess.run(["git", "init", "-q", self.root], check=True)
        (Path(self.root) / ".agent").mkdir()

    def load(self, user):
        (Path(self.root) / ".agent" / "config.json").write_text(json.dumps(user))
        return config.load(self.root)

    def test_a_section_that_is_not_an_object_is_named(self):
        with self.assertRaises(config.ConfigError) as e:
            self.load({"tracker": "github"})
        self.assertIn("tracker must be a JSON object (got a string)", str(e.exception))
        self.assertIn(".agent/config.json", str(e.exception))

    def test_nested_sections_are_checked(self):
        with self.assertRaises(config.ConfigError) as e:
            self.load({"loop": {"tdd": []}})
        self.assertIn("loop.tdd must be a JSON object (got a list)", str(e.exception))

    def test_every_bad_section_is_listed(self):
        with self.assertRaises(config.ConfigError) as e:
            self.load({"tracker": 1, "merge": None})
        self.assertIn("tracker", str(e.exception))
        self.assertIn("merge", str(e.exception))

    def test_a_config_that_is_not_an_object(self):
        with self.assertRaises(config.ConfigError) as e:
            self.load([1, 2])
        self.assertIn("must be a JSON object (got a list)", str(e.exception))

    def test_a_good_config_loads(self):
        cfg = self.load({"tracker": {"type": "markdown"}, "gates": []})
        self.assertEqual(cfg["tracker"]["type"], "markdown")

    def test_the_error_is_a_one_line_cli_error(self):
        self.assertTrue(issubclass(config.ConfigError, RuntimeError))  # cli.entry prints RuntimeError as one line


if __name__ == "__main__":
    unittest.main()
