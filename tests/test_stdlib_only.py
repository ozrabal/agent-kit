import ast
import sys
import tempfile
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "agentkit"


def outside_stdlib(folder):
    """(file name, line, module) for each absolute import in folder/*.py whose top-level
    name is neither in the standard library nor agentkit itself."""
    allowed = set(sys.stdlib_module_names) | {"agentkit"}
    found = []
    for path in sorted(Path(folder).glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module]
            else:
                continue
            found += [(path.name, node.lineno, name) for name in names
                      if name.split(".")[0] not in allowed]
    return sorted(found)


class StdlibOnly(unittest.TestCase):
    def test_finds_third_party_imports(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "mod.py").write_text(
                "import os, requests\n"
                "from yaml import safe_load\n"
                "from . import sibling\n"
                "from .util import x\n"
                "import agentkit.util\n"
                "from agentkit import loop\n"
                "def f():\n"
                "    import rich.console\n"
            )
            self.assertEqual(outside_stdlib(tmp), [
                ("mod.py", 1, "requests"),
                ("mod.py", 2, "yaml"),
                ("mod.py", 8, "rich.console"),
            ])

    def test_agentkit_imports_only_the_standard_library(self):
        found = outside_stdlib(PACKAGE)
        self.assertEqual(found, [], "agentkit/ must use the standard library only: "
                         + ", ".join(f"{f}:{n} {m}" for f, n, m in found))


if __name__ == "__main__":
    unittest.main()
