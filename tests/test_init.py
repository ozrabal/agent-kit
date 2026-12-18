"""init.detect: the draft implement.allow_bash is narrow (no bare interpreters or task runners)."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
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
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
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


class Guided(unittest.TestCase):
    """init --guided: the proposed config as a diff, each gate and allowlist entry explained, a write only after yes."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.root, check=True)
        (self.root / "pyproject.toml").write_text("[tool.ruff]\n")
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        self.cfgp = self.root / ".agent/config.json"

    def guided(self, answer):
        lines, asked = [], []
        with redirect_stderr(io.StringIO()):
            init.init(guided=True, ask=lambda q: asked.append(q) or answer, out=lines.append)
        return "\n".join(lines), asked

    def test_no_writes_nothing(self):
        text, asked = self.guided("n")
        self.assertEqual(len(asked), 1)
        self.assertIn("+++ .agent/config.json", text)
        self.assertIn('+  "gates": [', text)
        self.assertFalse(self.cfgp.exists())
        self.assertFalse((self.root / ".gitignore").exists())
        self.assertFalse((self.root / ".knowledge").exists())

    def test_explains_each_gate_and_allowlist_entry(self):
        text, _ = self.guided("n")
        for line in ("gate ruff: `ruff check .`", "gate pytest: `pytest -q`", "autofix ruff-format: `ruff format .`",
                     "allow `pytest *`", "allow `ruff *`"):
            self.assertIn(line, text)

    def test_yes_writes_the_shown_config(self):
        text, _ = self.guided("y")
        cfg = json.loads(self.cfgp.read_text())
        self.assertEqual([g["name"] for g in cfg["gates"]], ["ruff", "pytest"])
        self.assertTrue((self.root / ".gitignore").exists())

    def existing(self, cfg):
        self.cfgp.parent.mkdir()
        self.cfgp.write_text(json.dumps(cfg) + "\n")  # compact, as people write it by hand

    def test_existing_config_keeps_its_values_and_gains_the_detected(self):
        self.existing({"gates": [{"name": "mine", "cmd": "make check"}, {"name": "pytest", "cmd": "pytest -x"}],
                       "loop": {"max_fix_rounds": 3}, "implement": {"allow_bash": ["make *"]}})
        text, _ = self.guided("y")
        added = {l[1:] for l in text.splitlines() if l.startswith("+")}
        removed = [l[1:] for l in text.splitlines() if l.startswith("-") and not l.startswith("---")]
        self.assertTrue(removed)
        self.assertTrue(all(l + "," in added for l in removed), removed)  # only a comma before a new key
        cfg = json.loads(self.cfgp.read_text())
        self.assertEqual([(g["name"], g["cmd"]) for g in cfg["gates"]],
                         [("mine", "make check"), ("pytest", "pytest -x"), ("ruff", "ruff check .")])
        self.assertEqual(cfg["loop"], {"max_fix_rounds": 3})
        self.assertEqual(cfg["implement"]["allow_bash"], ["make *", "pytest *", "ruff *"])

    def test_existing_config_untouched_on_no(self):
        self.existing({"gates": []})
        text, _ = self.guided("n")
        self.assertIn("--- .agent/config.json", text)
        self.assertEqual(json.loads(self.cfgp.read_text()), {"gates": []})

    def test_tracker_flag_sets_the_type_of_an_existing_config(self):
        self.existing({"tracker": {"type": "github", "file": "docs/todo.md"}})
        lines = []
        with redirect_stderr(io.StringIO()):
            init.init(guided=True, tracker="markdown", ask=lambda q: "y", out=lines.append)
        self.assertEqual(json.loads(self.cfgp.read_text())["tracker"]["type"], "markdown")
        self.assertEqual(json.loads(self.cfgp.read_text())["tracker"]["file"], "docs/todo.md")

    def test_no_change_asks_nothing(self):
        self.guided("y")
        text, asked = self.guided("y")
        self.assertEqual(asked, [])
        self.assertIn("no change", text)

    def test_end_of_input_is_a_no(self):
        def eof(q):
            raise EOFError
        with redirect_stderr(io.StringIO()):
            init.init(guided=True, ask=eof, out=lambda line: None)
        self.assertFalse(self.cfgp.exists())

    def test_lists_the_other_files_a_yes_writes(self):
        lines = []
        with redirect_stderr(io.StringIO()):
            init.init(guided=True, tracker="markdown", claude_md=True, ask=lambda q: "n", out=lines.append)
        text = "\n".join(lines)
        for name in ("BACKLOG.md", ".gitignore", ".knowledge/", "CLAUDE.md"):
            self.assertIn(name, text)
        self.assertFalse((self.root / "BACKLOG.md").exists())

    def test_unchanged_config_still_offers_the_other_files(self):
        self.guided("y")
        lines, asked = [], []
        with redirect_stderr(io.StringIO()):
            init.init(guided=True, claude_md=True, ask=lambda q: asked.append(q) or "y", out=lines.append)
        self.assertIn("no change", "\n".join(lines))
        self.assertEqual(len(asked), 1)
        self.assertIn("agent-kit kb context", (self.root / "CLAUDE.md").read_text())

    def test_unreadable_config_is_named_before_it_is_replaced(self):
        self.cfgp.parent.mkdir()
        self.cfgp.write_text("{not json")
        text, _ = self.guided("n")
        self.assertIn("not a JSON object", text)
        self.assertEqual(self.cfgp.read_text(), "{not json")

    def test_odd_shapes_do_not_crash(self):
        self.existing({"gates": [{"name": "x"}, {"cmd": "a"}],
                       "autofix": {"name": "f"}, "implement": {"allow_bash": "make *"}})
        text, _ = self.guided("y")
        cfg = json.loads(self.cfgp.read_text())
        self.assertEqual(cfg["autofix"], {"name": "f"})
        self.assertIn({"cmd": "a"}, cfg["gates"])
        self.assertIn("gate x", text)

    def test_nameless_entries_merge_by_value(self):
        self.assertEqual(init.merge([{"cmd": "a"}], [{"cmd": "a"}, {"cmd": "b"}]), [{"cmd": "a"}, {"cmd": "b"}])


if __name__ == "__main__":
    unittest.main()
