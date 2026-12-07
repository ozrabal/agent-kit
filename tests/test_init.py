"""init.detect: the draft implement.allow_bash is narrow (no bare interpreters or task runners)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentkit import allowlist, init  # noqa: E402


class Detect(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def allow(self, files):
        for name, text in files.items():
            (self.root / name).write_text(text)
        allow = init.detect(self.root)["allow"]
        self.assertEqual(allowlist.lint(allow), [])
        return allow

    def test_node_needs_nothing_beyond_its_gate_scripts(self):
        pkg = {"scripts": {"lint": "eslint .", "test": "vitest"}}
        self.assertEqual(self.allow({"package.json": json.dumps(pkg), "pnpm-lock.yaml": ""}), [])

    def test_python_allows_its_tools_not_the_interpreter(self):
        self.assertEqual(self.allow({"pyproject.toml": "[tool.ruff]\n[tool.mypy]\n"}),
                         ["pytest *", "ruff *", "mypy *"])

    def test_python_without_ruff_or_mypy(self):
        self.assertEqual(self.allow({"pyproject.toml": "[project]\n"}), ["pytest *"])

    def test_rust(self):
        self.assertEqual(self.allow({"Cargo.toml": "[package]\n"}),
                         ["cargo fmt *", "cargo clippy *", "cargo test *"])

    def test_go(self):
        self.assertEqual(self.allow({"go.mod": "module x\n"}), ["gofmt *", "go vet *", "go test *"])

    def test_makefile_needs_nothing_beyond_its_gate_targets(self):
        self.assertEqual(self.allow({"Makefile": "lint:\n\ttrue\ntest:\n\ttrue\n"}), [])


if __name__ == "__main__":
    unittest.main()
