"""riskscan: risky code patterns in the added lines of a diff (no LLM)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import riskscan  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402
from agentkit.loop import Run  # noqa: E402
from test_review_plan import pr_body  # noqa: E402
from test_review_verify import Harness  # noqa: E402


def diff(path, *added, removed=(), context=()):
    body = [f" {c}" for c in context] + [f"-{r}" for r in removed] + [f"+{a}" for a in added]
    return (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -10,{len(context) + len(removed)} +20,{len(context) + len(added)} @@\n" + "\n".join(body) + "\n")


class Defaults(unittest.TestCase):
    CASES = [
        ("eval", "app.py", "x = eval(data)"),
        ("exec", "app.py", "exec(code)"),
        ("shell=True", "app.py", "subprocess.run(cmd, shell=True)"),
        ("verify=False", "app.py", "requests.get(url, verify=False)"),
        ("pickle.load", "app.py", "obj = pickle.loads(blob)"),
        ("yaml.load without a safe loader", "app.py", "cfg = yaml.load(f)"),
        (".innerHTML =", "ui.js", "el.innerHTML = html"),
        ("dangerouslySetInnerHTML", "ui.tsx", "<div dangerouslySetInnerHTML={{__html: x}} />"),
        ("${{ github.event. in a workflow run:", ".github/workflows/ci.yml",
         "      run: echo \"${{ github.event.pull_request.title }}\""),
        ("pull_request_target", ".github/workflows/ci.yml", "on: pull_request_target"),
        ("hard-coded secret", "conf.py", 'KEY = "ghp_' + "a" * 30 + '"'),
    ]

    def test_each_default_pattern_matches_an_added_line(self):
        for name, path, line in self.CASES:
            with self.subTest(name):
                got = riskscan.scan(diff(path, "ok = 1", line))
                self.assertEqual([(g["pattern"], g["file"], g["line"]) for g in got], [(name, path, 21)])
                self.assertEqual(got[0]["text"], "(redacted)" if name == "hard-coded secret" else line.strip())

    def test_removed_and_context_lines_never_match(self):
        self.assertEqual(riskscan.scan(diff("app.py", "ok = 1", removed=["eval(x)"], context=["exec(y)"])), [])

    def test_safe_yaml_loader_and_workflow_expression_outside_run_do_not_match(self):
        self.assertEqual(riskscan.scan(diff("a.py", "yaml.load(f, Loader=yaml.SafeLoader)")), [])
        self.assertEqual(riskscan.scan(diff(".github/workflows/ci.yml",
                                            "    if: ${{ github.event.pull_request.draft }}")), [])
        self.assertEqual(riskscan.scan(diff("notes.yml", "run: echo ${{ github.event.x }}")), [])

    def test_every_token_kind_is_a_secret_and_its_text_is_never_kept(self):
        tokens = ["ghp_" + "a" * 30, "github_pat_" + "a" * 30, "sk-ant-" + "a" * 30, "AKIA" + "A" * 16,
                  "xoxb-" + "1" * 12, "glpat-" + "a" * 22, "eyJ" + "a" * 10 + ".eyJ" + "b" * 10 + "." + "c" * 10,
                  "sk_live_" + "a" * 20, "AIza" + "a" * 35, "-----BEGIN RSA PRIVATE KEY-----"]
        for t in tokens:
            with self.subTest(t[:12]):
                got = riskscan.scan(diff("conf.py", f'KEY = "{t}"'))
                self.assertEqual([(g["pattern"], g["text"]) for g in got], [("hard-coded secret", "(redacted)")])

    def test_yaml_safe_loader_only_in_a_comment_still_matches(self):
        self.assertEqual(len(riskscan.scan(diff("a.py", "yaml.load(f)  # TODO SafeLoader"))), 1)

    def test_workflow_expression_in_a_run_block_matches_until_the_block_ends(self):
        d = diff(".github/workflows/ci.yml", "      - run: |", "          echo ${{ github.event.issue.title }}",
                 "        env:", "          T: ${{ github.event.issue.title }}")
        self.assertEqual([g["line"] for g in riskscan.scan(d)], [21])

    def test_run_block_opened_in_context_lines_counts(self):
        d = diff(".github/workflows/ci.yml", "          echo ${{ github.event.issue.body }}", context=["      run: >-"])
        self.assertEqual([g["line"] for g in riskscan.scan(d)], [21])

    def test_added_line_starting_with_plus_plus_is_content_not_a_header(self):
        d = diff("a.py", "++ x", "eval(y)")
        self.assertEqual([(g["file"], g["line"]) for g in riskscan.scan(d)], [("a.py", 21)])

    def test_quoted_paths_are_unquoted(self):
        d = diff("x", "on: pull_request_target").replace("+++ b/x", '+++ "b/.github/workflows/my ci\\303\\251.yml"')
        self.assertEqual([g["file"] for g in riskscan.scan(d)], [".github/workflows/my ci\u00e9.yml"])

    def test_identifiers_ending_in_eval_do_not_match(self):
        self.assertEqual(riskscan.scan(diff("a.py", "model.eval()", "self.exec_(x)", "retrieval(q)")), [])


class Extra(unittest.TestCase):
    def test_project_patterns_add_to_the_defaults(self):
        got = riskscan.scan(diff("a.py", "os.system(cmd)", "eval(x)"), [r"os\.system\("])
        self.assertEqual([g["pattern"] for g in got], [r"os\.system\(", "eval"])

    def test_line_numbers_follow_hunks_and_files(self):
        d = diff("a.py", "x = 1", context=["c"]) + diff("b.py", "x = 2", "eval(z)")
        self.assertEqual([(g["file"], g["line"]) for g in riskscan.scan(d)], [("b.py", 21)])



EVAL = {"pattern": "eval", "file": "app.py", "line": 1, "text": "x = eval(data)"}


class BadPatterns(unittest.TestCase):
    def test_a_project_regex_that_does_not_compile_is_skipped(self):
        self.assertEqual([g["pattern"] for g in riskscan.scan(diff("a.py", "eval(x)"), ["(", r"x\)"])], ["eval", r"x\)"])
        self.assertEqual(riskscan.compiled(["(", "ok"])[1], ["("])

    def test_doctor_warns_about_it(self):
        import copy
        from agentkit import doctor
        c = copy.deepcopy(DEFAULTS)
        c["review"]["patterns"] = ["("]
        r = doctor.check_review_patterns(type("Ctx", (), {"cfg": c})())
        self.assertTrue(r[0]["warn"])
        self.assertIn("(", r[0]["hint"])


class InTheLoop(Harness):
    def claude(self, text, *, cwd, step, cost_log=None, **kw):
        if step.startswith("review"):
            self.review_text = text
        return super().claude(text, cwd=cwd, step=step, cost_log=cost_log, **kw)

    def test_a_match_is_a_forced_check_in_the_prompt_and_in_state(self):
        self.cfg["review"]["verify"] = False
        res, _, _ = self.review({"app.py": "x = eval(data)\n"})
        self.assertIn("## Forced checks", self.review_text)
        self.assertIn("`app.py:1` eval: x = eval(data)", self.review_text)
        self.assertEqual(res["plan"]["tier"], "full")
        self.assertEqual(Run(self.cfg, 7)["reviews"][-1]["risky"], [EVAL])

    def test_no_match_no_forced_checks_section(self):
        self.cfg["review"]["verify"] = False
        res, _, _ = self.review({"app.py": "x = 2\n"})
        self.assertNotIn("Forced checks", self.review_text)
        self.assertEqual(res["risky"], [])

    def test_project_patterns_from_config(self):
        self.cfg["review"]["verify"] = False
        self.cfg["review"]["patterns"] = [r"os\.system\("]
        res, _, _ = self.review({"app.py": "os.system(cmd)\n"})
        self.assertEqual([m["pattern"] for m in res["risky"]], [r"os\.system\("])


class Shown(unittest.TestCase):
    def test_default_patterns_config_is_empty(self):
        self.assertEqual(DEFAULTS["review"]["patterns"], [])

    def test_pr_review_section_lists_the_matches(self):
        plan = {"run": True, "model": "opus", "reason": "risky pattern eval at app.py:1", "tier": "full"}
        body = pr_body([{"pass": True, "plan": plan, "findings": [], "criteria": [], "risky": [EVAL]}])
        self.assertIn("Risky patterns checked:\n- `app.py:1` eval", body)

    def test_log_lists_the_matches(self):
        import io, json, os, subprocess, tempfile
        from contextlib import redirect_stderr
        from unittest import mock
        from agentkit import cli
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        (root / ".agent" / "runs" / "7").mkdir(parents=True)
        (root / ".agent" / "config.json").write_text('{"gates": []}')
        plan = {"run": True, "model": "opus", "reason": "r", "tier": "full"}
        (root / ".agent" / "runs" / "7" / "state.json").write_text(json.dumps(
            {"number": 7, "reviews": [{"plan": plan, "findings": [], "risky": [EVAL]}]}))
        cwd = os.getcwd()
        os.chdir(root)
        self.addCleanup(os.chdir, cwd)
        with redirect_stderr(io.StringIO()), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(cli.main(["log", "7"]), 0)
        self.assertIn("1. FULL opus: r; risky: eval `app.py:1`\n", out.getvalue())


if __name__ == "__main__":
    unittest.main()
