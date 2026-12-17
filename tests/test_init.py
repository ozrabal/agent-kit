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


class Template(unittest.TestCase):
    def test_backlog_template_parses_clean(self):
        from agentkit import backlog
        self.assertEqual(backlog.problems(backlog.TEMPLATE), [])
        self.assertEqual(backlog.parse(backlog.TEMPLATE)[0]["status"], "todo")

    def test_init_markdown_writes_config_and_file_once(self):
        import os
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        import subprocess
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
        cwd = os.getcwd()
        os.chdir(root)
        self.addCleanup(os.chdir, cwd)
        init.init(tracker="markdown")
        self.assertEqual(json.loads((root / ".agent/config.json").read_text())["tracker"]["type"], "markdown")
        (root / "BACKLOG.md").write_text("mine\n")
        init.init(force=True, tracker="markdown")
        self.assertEqual((root / "BACKLOG.md").read_text(), "mine\n")

    def test_init_tracker_updates_an_existing_config_and_its_file(self):
        import os
        import subprocess
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
        (root / ".agent").mkdir()
        (root / ".agent/config.json").write_text(json.dumps({"tracker": {"file": "docs/todo.md"}, "gates": ["x"]}))
        (root / "docs").mkdir()
        cwd = os.getcwd()
        os.chdir(root)
        self.addCleanup(os.chdir, cwd)
        init.init(tracker="markdown")
        cfg = json.loads((root / ".agent/config.json").read_text())
        self.assertEqual((cfg["tracker"], cfg["gates"]), ({"file": "docs/todo.md", "type": "markdown"}, ["x"]))
        self.assertTrue((root / "docs/todo.md").exists())
        self.assertFalse((root / "BACKLOG.md").exists())


if __name__ == "__main__":
    unittest.main()
