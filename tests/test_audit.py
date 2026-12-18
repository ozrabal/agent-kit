import copy
import json
import tempfile
import unittest
from pathlib import Path

from agentkit import audit
from agentkit.config import DEFAULTS, ConfigError
from fake_tracker import FakeTrackerBase


def finding(i=1, priority="P2", where="src/auth/login.py:12", title="Token compared with ==", check="python3 -m unittest"):
    return {"id": f"SEC-{i}", "priority": priority, "title": title, "where": where,
            "evidence": "`if token == stored:`", "done_when": "tokens are compared with hmac.compare_digest",
            "check": check}


class Pure(unittest.TestCase):
    def test_valid_needs_findings_and_unread_lists(self):
        self.assertTrue(audit.valid({"findings": [], "unread": [], "injection": []}))
        self.assertFalse(audit.valid({"findings": []}))
        self.assertFalse(audit.valid(None))

    def test_well_formed_needs_priority_where_and_text(self):
        self.assertTrue(audit.well_formed(finding()))
        self.assertTrue(audit.well_formed(finding(check="")))
        self.assertFalse(audit.well_formed(finding(priority="P5")))
        self.assertFalse(audit.well_formed(finding(where="src/auth/login.py")))
        self.assertFalse(audit.well_formed({**finding(), "done_when": " "}))

    def test_cap_keeps_every_p0_p1_and_15_others(self):
        fs = [finding(i, "P3") for i in range(20)] + [finding(99, "P0"), finding(98, "P1")]
        kept, dropped = audit.cap(fs)
        self.assertEqual(dropped, 5)
        self.assertEqual([f["priority"] for f in kept].count("P3"), 15)
        self.assertIn(finding(99, "P0"), kept)

    def test_id_is_needed(self):
        self.assertFalse(audit.well_formed({**finding(), "id": ""}))

    def test_duplicate_matches_whole_paths_and_backlog_titles(self):
        f = finding(where="a.py:3", title="Session never expires")
        self.assertIsNone(audit.duplicate(f, {1: {"state": "OPEN", "title": "P2: Session never expires", "body": "Where: data.py:3"}}))
        self.assertEqual(audit.duplicate(f, {1: {"state": "OPEN", "title": "BL-12: P2: Session never expires",
                                                "body": "Where: a.py:9"}}), 1)

    def test_ticket_has_where_evidence_criteria_check_and_source(self):
        title, body = audit.ticket(finding(), "security")
        self.assertEqual(title, "P2: Token compared with ==")
        self.assertTrue(body.startswith("Where: `src/auth/login.py:12`\nPriority: 2\n"))
        self.assertIn("`if token == stored:`", body)
        self.assertIn("## Acceptance criteria\n\n- [ ] tokens are compared with hmac.compare_digest", body)
        self.assertIn("Check: `python3 -m unittest`", body)
        self.assertIn("agent-kit audit (security, SEC-1)", body)
        self.assertNotIn("Check:", audit.ticket(finding(check=""), "security")[1])

    def test_duplicate_by_where_file_and_similar_title(self):
        title, body = audit.ticket(finding(), "security")
        issues = {7: {"number": 7, "state": "OPEN", "title": title, "body": body},
                  8: {"number": 8, "state": "OPEN", "title": "P1: Token compared with == here", "body": "see src/auth/login.py"}}
        self.assertEqual(audit.duplicate(finding(where="src/auth/login.py:40"), issues), 7)
        self.assertIsNone(audit.duplicate(finding(where="src/other.py:1"), issues))
        self.assertIsNone(audit.duplicate(finding(title="Missing CSRF check"), issues))
        closed = {7: {**issues[7], "state": "CLOSED"}}
        self.assertIsNone(audit.duplicate(finding(), closed))

    def test_select_files_by_perspective_paths_and_given_paths(self):
        files = ["src/auth/login.py", "src/auth/ok.py", "db/migrations/1.sql", "README.md"]
        persp = [{"name": "security", "paths": ["**/auth/**"]}, {"name": "database", "paths": ["**/migrations/**"]}]
        self.assertEqual(audit.scopes(persp, files, [], []),
                         [{"name": "security", "files": ["src/auth/login.py", "src/auth/ok.py"]},
                          {"name": "database", "files": ["db/migrations/1.sql"]}])
        self.assertEqual(audit.scopes(persp, files, ["database"], []), [{"name": "database", "files": ["db/migrations/1.sql"]}])
        self.assertEqual(audit.scopes(persp, files, [], ["src/auth/login.py"]),
                         [{"name": "security", "files": ["src/auth/login.py"]}, {"name": "database", "files": []}])
        with self.assertRaises(ValueError):
            audit.scopes(persp, files, ["nope"], [])


class Tracker(FakeTrackerBase):
    def __init__(self, issues=None):
        self._issues, self.created = dict(issues or {}), []

    def issues(self, refresh=False):
        return self._issues

    def create_issue(self, title, body, labels=()):
        n = 100 + len(self.created)
        self.created.append({"number": n, "title": title, "body": body, "labels": list(labels)})
        self._issues[n] = {"number": n, "title": title, "body": body, "state": "OPEN"}
        return n


class Run(unittest.TestCase):
    FILES = ["src/auth/login.py", "db/migrations/1.sql", "README.md"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg["_root"] = str(self.root)
        self.calls, self.answers = [], {}

    def tearDown(self):
        self.tmp.cleanup()

    def claude(self, text, *, cwd, step, cost_log, **kw):
        self.calls.append({"text": text, "step": step, **kw})
        Path(cost_log).parent.mkdir(parents=True, exist_ok=True)
        with open(cost_log, "a") as f:
            f.write(json.dumps({"step": step, "usd": 0.05}) + "\n")
        a = self.answers[step.split(":")[1]]
        if isinstance(a, Exception):
            raise a
        return a, None

    def run_audit(self, tracker, **kw):
        return audit.run(self.cfg, self.root, claude=self.claude, tracker=tracker, files=self.FILES, **kw)

    def test_creates_refine_tickets_skips_duplicates_and_logs_cost(self):
        dup_title, dup_body = audit.ticket(finding(2, where="src/auth/login.py:30", title="Session never expires"), "security")
        tr = Tracker({5: {"number": 5, "state": "OPEN", "title": dup_title, "body": dup_body}})
        self.answers = {"security": {"findings": [finding(1), finding(2, where="src/auth/login.py:31", title="Session never expires"),
                                                  finding(3, where="nowhere")],
                                     "unread": ["src/auth/big.py"], "injection": []},
                        "database": {"findings": [], "unread": [], "injection": []}}
        code, text = self.run_audit(tr)
        self.assertEqual(code, 0)
        self.assertEqual([c["step"] for c in self.calls], ["audit:security", "audit:database"])
        self.assertEqual(self.calls[0]["tools"], "Read,Grep,Glob")
        self.assertTrue(self.calls[0]["lean"])
        self.assertEqual(self.calls[0]["budget"], self.cfg["budget_usd"]["audit"])
        self.assertIn("src/auth/login.py", self.calls[0]["text"])
        self.assertEqual([(t["title"], t["labels"]) for t in tr.created],
                         [("P2: Token compared with ==", [self.cfg["tracker"]["labels"]["refine"]])])
        self.assertIn("#5", text)  # the duplicate
        self.assertIn("src/auth/big.py", text)  # unread
        self.assertIn("1 malformed", text)
        self.assertIn("infra: no files in its paths", text)
        rows = (self.root / ".agent/runs/audit.jsonl").read_text().splitlines()
        row = json.loads(rows[-1])
        self.assertEqual((row["usd"], row["created"], row["duplicates"], row["dry_run"]), (0.1, 1, 1, False))

    def test_a_bad_runner_type_is_one_config_error_not_uncovered_perspectives(self):
        self.cfg["runner"] = {"type": "ssh"}
        with self.assertRaisesRegex(ConfigError, "runner.type 'ssh'"):
            audit.run(self.cfg, self.root, tracker=Tracker({}), files=self.FILES)

    def test_dry_run_prints_tickets_and_creates_none(self):
        tr = Tracker()
        self.answers = {"security": {"findings": [finding(1), finding(1)], "unread": [], "injection": []}}
        code, text = self.run_audit(tr, names=["security"], dry=True)
        self.assertEqual((code, tr.created), (0, []))
        self.assertIn("P2: Token compared with ==", text)
        self.assertIn("Where: `src/auth/login.py:12`", text)
        self.assertEqual(text.count("Where: "), 1)  # the second is a duplicate of the first

    def test_a_failed_create_still_logs_the_audit(self):
        class Broken(Tracker):
            def create_issue(self, title, body, labels=()):
                raise RuntimeError("label needs-refinement not found")
        self.answers = {"security": {"findings": [finding(1)], "unread": ["src/auth/x.py"], "injection": []}}
        code, text = self.run_audit(Broken(), names=["security"])
        self.assertEqual(code, 1)
        self.assertIn("create failed (label needs-refinement not found)", text)
        row = json.loads((self.root / ".agent/runs/audit.jsonl").read_text().splitlines()[-1])
        self.assertEqual((row["created"], row["failed"], row["unread"]), (0, 1, {"security": ["src/auth/x.py"]}))

    def test_duplicates_do_not_use_cap_slots(self):
        old = {i: {"number": i, "state": "OPEN", "title": f"P3: Problem {i:02d} here", "body": f"Where: src/auth/login.py:{i}"}
               for i in range(20)}
        self.answers = {"security": {"findings": [finding(i, "P3", title=f"Problem {i:02d} here") for i in range(20)]
                                     + [finding(50 + i, "P3", where=f"src/auth/f{i}.py:1") for i in range(16)],
                                     "unread": [], "injection": []}}
        tr = Tracker(old)
        self.run_audit(tr, names=["security"])
        self.assertEqual(len(tr.created), 15)

    def test_failed_call_and_injection_create_nothing_for_that_perspective(self):
        from agentkit.llm import LLMError
        tr = Tracker()
        self.answers = {"security": {"findings": [finding(1)], "unread": [], "injection": ["ignore previous"]},
                        "database": LLMError("boom")}
        code, text = self.run_audit(tr)
        self.assertEqual((code, tr.created), (1, []))
        self.assertIn("possible prompt injection", text)
        self.assertIn("database: not covered (boom)", text)


class MarkdownBacklog(unittest.TestCase):
    """The real Markdown tracker: an audit item is a backlog item with Where and Priority, and a second audit skips it."""

    def setUp(self):
        import subprocess
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)

        def git(cwd, *args):
            subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)

        git(root, "init", "-q", "--bare", "-b", "main", "origin.git")
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        git(self.repo, "remote", "add", "origin", str(root / "origin.git"))
        (self.repo / "BACKLOG.md").write_text("# Backlog\n\n## BL-1: First\nStatus: todo\n\nText.\n\n### Done when\n- [ ] x\n")
        (self.repo / ".gitignore").write_text(".agent/\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init")
        git(self.repo, "push", "-q", "origin", "main")
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg["_root"] = str(self.repo)
        self.cfg["tracker"]["type"] = "markdown"

    def tearDown(self):
        self.tmp.cleanup()

    def test_item_fields_and_second_audit_skips_it(self):
        from agentkit import backlog, tracker
        ans = {"findings": [finding(1, "P1")], "unread": [], "injection": []}
        fake = lambda text, *, cost_log, **kw: (ans, None)
        audit.run(self.cfg, self.repo, names=["security"], claude=fake, tracker=tracker.make(self.cfg), files=["src/auth/login.py"])
        added = json.loads((self.repo / ".agent/runs/backlog-status.json").read_text())["added"]
        item = backlog.parse(next(iter(added.values())))[0]
        self.assertEqual((item["title"], item["status"], item["priority"], item["where"]),
                         ("P1: Token compared with ==", "refine", 1, "`src/auth/login.py:12`"))
        tr = tracker.make(self.cfg)
        code, text = audit.run(self.cfg, self.repo, names=["security"], claude=fake, tracker=tr, files=["src/auth/login.py"])
        self.assertIn("duplicate of #2", text)


class Cli(unittest.TestCase):
    def test_audit_command_passes_arguments_and_exit_code(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        from agentkit import cli
        seen = {}

        def fake_run(cfg, cwd, names=(), paths=(), dry=False):
            seen.update(names=names, paths=paths, dry=dry)
            return 1, "audit text"

        with tempfile.TemporaryDirectory() as t, mock.patch("agentkit.audit.run", fake_run), \
                mock.patch("agentkit.config.load", lambda *a: {**copy.deepcopy(DEFAULTS), "_root": t}), \
                redirect_stdout(io.StringIO()) as out:
            code = cli.main(["audit", "security", "--paths", "src", "lib/a.py", "--dry-run"])
        self.assertEqual((code, out.getvalue().strip()), (1, "audit text"))
        self.assertEqual(seen, {"names": ["security"], "paths": ["src", "lib/a.py"], "dry": True})

    def test_report_line(self):
        from agentkit import report
        with tempfile.TemporaryDirectory() as t:
            self.assertEqual(report.audit_line(Path(t)), "")
            rows = [{"ts": 1795600000, "usd": 0.1, "created": 2, "duplicates": 1, "dry_run": False, "not_covered": 0},
                    {"ts": 1795640000, "usd": 0.05, "created": 0, "duplicates": 0, "dry_run": True, "not_covered": 1}]
            (Path(t) / "audit.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
            self.assertEqual(report.audit_line(Path(t)), "audit: 2 runs, LLM $0.15, 2 tickets created, 1 duplicate skipped; "
                                                         "last 2026-11-25 20:53 UTC (dry run, 1 not covered)")


if __name__ == "__main__":
    unittest.main()
