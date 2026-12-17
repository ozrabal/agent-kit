"""The tracker interface (Tracker ABC) and the PR host (Forge) as the loop reaches them.
Run: python3 -m unittest tests.test_tracker_iface"""
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import backlog, tracker  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402
from agentkit.loop import Loop  # noqa: E402


def cfg(root):
    c = copy.deepcopy(DEFAULTS)
    c["_root"] = str(root)
    c["guard"]["required"] = False
    return c


class Interface(unittest.TestCase):
    def test_github_is_a_tracker_and_its_own_forge(self):
        gh = tracker.GitHub(cfg("/x"), run=None)
        self.assertIsInstance(gh, tracker.Tracker)
        self.assertIsInstance(gh, tracker.GitHubForge)
        self.assertIs(gh.forge, gh)

    def test_tracker_is_abstract(self):
        class Half(tracker.Tracker):
            def issues(self, refresh=False):
                return {}
        with self.assertRaises(TypeError):
            Half(cfg("/x"))

    def test_forge_has_no_issue_operations(self):
        f = tracker.GitHubForge(cfg("/x"), run=None)
        self.assertTrue(hasattr(f, "create_pr"))
        self.assertFalse(hasattr(f, "set_status"))


class LoopForge(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()

    def test_explicit_forge(self):
        t, f = object(), object()
        lp = Loop(cfg(self.root), claude=None, tracker=t, forge=f)
        self.assertIs(lp.forge, f)

    def test_tracker_forge_attribute(self):
        class T:
            forge = object()
        t = T()
        self.assertIs(Loop(cfg(self.root), claude=None, tracker=t).forge, T.forge)


BACKLOG = """# Backlog

## BL-1: Base
Status: done

### Done when
- [x] x

## BL-2: Second
Status: ready
Priority: 2
Blocked by: BL-1

Text.

### Done when
- [ ] a

## BL-3: Third
Status: ready
Priority: 1
Blocked by: BL-4

### Done when
- [ ] b

## BL-4: Fourth
Status: todo

### Done when
- [ ] c
"""


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def repo_with(text):
    """A clone whose origin/main has BACKLOG.md = text; returns the clone's path."""
    root = Path(tempfile.mkdtemp())
    git(root, "init", "-q", "--bare", "-b", "main", "origin.git")
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@t")
    git(repo, "config", "user.name", "t")
    git(repo, "remote", "add", "origin", str(root / "origin.git"))
    (repo / "BACKLOG.md").write_text(text)
    (repo / ".gitignore").write_text(".agent/\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "push", "-q", "origin", "main")
    return repo


class FakeGhIssues:
    """gh issue list/view/edit/comment over an in-memory issue list (the GitHub side of the shared cases)."""

    def __init__(self, issues):
        self.issues = issues  # number -> {title, body, labels, state}
        self.comments = {}

    def __call__(self, cmd, cwd=None, check=True, input=None, **kw):
        a = cmd[1:]
        def js(i):
            return {"number": i, **self.issues[i], "labels": [{"name": l} for l in self.issues[i]["labels"]],
                    "updatedAt": None, "url": f"u/{i}"}
        if a[:2] == ["issue", "list"]:
            return ok(json.dumps([js(i) for i in self.issues]))
        if a[:2] == ["issue", "view"] and "comments" in a:
            return ok(json.dumps({"comments": [{"author": {"login": "me"}, "authorAssociation": "OWNER", "body": b,
                                                "createdAt": "t"} for b in self.comments.get(int(a[2]), [])]}))
        if a[:2] == ["issue", "edit"]:
            i = self.issues[int(a[2])]
            for flag, val in zip(a[3::2], a[4::2]):
                if flag == "--add-label":
                    i["labels"].append(val)
                elif flag == "--remove-label":
                    i["labels"].remove(val)
                elif flag == "--body-file":
                    i["body"] = input
            return ok("")
        if a[:2] == ["issue", "comment"]:
            self.comments.setdefault(int(a[2]), []).append(input)
            return ok("https://x/issues/1#c")
        if a[:2] == ["issue", "close"]:
            self.issues[int(a[2])]["state"] = "CLOSED"
            return ok("")
        raise AssertionError(f"unexpected: {cmd}")


def ok(stdout):
    return subprocess.CompletedProcess([], 0, stdout, "")


def github(c):
    lab = c["tracker"]["labels"]
    c["tracker"]["trusted_authors_only"] = False
    body = lambda crit, bl: f"Text.\n\n## Acceptance criteria\n- [ ] {crit}\n" + (f"\n## Blocked by\n- #{bl}\n" if bl else "")
    return tracker.GitHub(c, run=FakeGhIssues({
        1: {"title": "BL-1: Base", "body": body("x", None), "labels": [lab["done"]], "state": "CLOSED"},
        2: {"title": "BL-2: Second", "body": body("a", 1), "labels": [lab["ready"]], "state": "OPEN"},
        3: {"title": "BL-3: Third", "body": body("b", 4), "labels": [lab["ready"]], "state": "OPEN"},
        4: {"title": "BL-4: Fourth", "body": body("c", None), "labels": [], "state": "OPEN"}}))


def markdown(c):
    c["_root"] = str(repo_with(BACKLOG))
    c["tracker"]["type"] = "markdown"
    return tracker.make(c)


class Shared:
    """The cases both adapters must pass (the loop's view of a tracker)."""

    def make(self):
        raise NotImplementedError

    def setUp(self):
        self.c = cfg(tempfile.mkdtemp())
        self.tr = self.make()

    def test_keys_blockers_and_done(self):
        cands = {x["key"]: x for x in self.tr.candidates()}
        self.assertEqual(set(cands), {"BL-2", "BL-3"})
        self.assertEqual((cands["BL-2"]["blocked_by"], cands["BL-2"]["unmet"]), ([1], []))
        self.assertEqual(cands["BL-3"]["unmet"], [4])
        self.assertTrue(self.tr.is_done(self.tr.get(1)))
        self.assertFalse(self.tr.is_done(self.tr.get(4)))

    def test_status_moves(self):
        lab = self.c["tracker"]["labels"]
        self.tr.set_status(2, "ready", "wip")
        self.assertEqual(self.tr.get(2)["labels"], [lab["wip"]])
        self.assertEqual([i["number"] for i in self.tr.wip()], [2])
        self.assertNotIn(2, [x["number"] for x in self.tr.candidates()])
        self.tr.remove_label(2, "wip")
        self.assertEqual(self.tr.get(2)["labels"], [])
        self.tr.set_status(2, None, "needs_human")
        self.assertIn(lab["needs_human"], self.tr.get(2)["labels"])
        self.tr.close(2)
        self.assertEqual(self.tr.get(2)["state"], "CLOSED")

    def test_comments_round_trip(self):
        self.tr.issue_comment(2, "first\n## heading")
        got = self.tr.issue_comments(2)
        self.assertEqual([x["body"] for x in got], ["first\n## heading"])
        self.assertIn(got[0]["association"], self.c["pr"]["trusted_associations"])

    def test_body_is_seen_with_the_criteria_heading_and_edits_stick(self):
        from agentkit import refine
        self.assertEqual(refine.criteria(self.tr.get(2)["body"]), ["a"])
        new = refine.with_criteria(self.tr.get(2)["body"], ["a", "more"], "acceptance criteria", "blocked by")
        self.tr.edit_body(2, new)
        self.assertEqual(refine.criteria(self.tr.issues(refresh=True)[2]["body"]), ["a", "more"])


class GitHubShared(Shared, unittest.TestCase):
    def make(self):
        return github(self.c)


class MarkdownShared(Shared, unittest.TestCase):
    def make(self):
        return markdown(self.c)


class MarkdownOnly(unittest.TestCase):
    def setUp(self):
        self.c = cfg(tempfile.mkdtemp())
        self.tr = markdown(self.c)

    def test_candidates_by_priority_then_number(self):
        self.assertEqual([x["key"] for x in self.tr.candidates()], ["BL-3", "BL-2"])

    def test_issue_shape(self):
        i = self.tr.get(2)
        self.assertEqual((i["title"], i["state"], i["url"]), ("BL-2: Second", "OPEN", "BACKLOG.md#BL-2"))
        self.assertIsNone(self.tr.untrusted(i))

    def test_overlay_survives_a_new_tracker_and_lives_in_runs(self):
        self.tr.set_status(2, "ready", "wip")
        self.tr.issue_comment(2, "q?")
        again = tracker.make(self.c)
        self.assertEqual(again.get(2)["labels"], [self.c["tracker"]["labels"]["wip"]])
        self.assertEqual([x["body"] for x in again.issue_comments(2)], ["q?"])
        self.assertTrue((Path(self.c["_root"]) / ".agent" / "runs" / "backlog-status.json").exists())

    def test_base_done_drops_the_overlay_status(self):
        self.tr.set_status(2, "ready", "wip")
        repo = Path(self.c["_root"])
        (repo / "BACKLOG.md").write_text(BACKLOG.replace("Status: ready\nPriority: 2", "Status: done\nPriority: 2"))
        git(repo, "commit", "-qam", "done")
        git(repo, "push", "-q", "origin", "main")
        self.assertEqual(self.tr.issues(refresh=True)[2]["state"], "CLOSED")
        self.assertNotIn("BL-2", json.loads((repo / ".agent/runs/backlog-status.json").read_text()))

    def test_reads_origin_not_the_working_tree(self):
        (Path(self.c["_root"]) / "BACKLOG.md").write_text(BACKLOG.replace("BL-4: Fourth", "BL-4: Local edit"))
        self.assertEqual(self.tr.issues(refresh=True)[4]["title"], "BL-4: Fourth")

    def test_a_broken_file_raises_with_its_problems(self):
        repo = Path(self.c["_root"])
        (repo / "BACKLOG.md").write_text("## BL-1: x\nStatus: maybe\n\n### Done when\n- a\n")
        git(repo, "commit", "-qam", "bad")
        git(repo, "push", "-q", "origin", "main")
        with self.assertRaisesRegex(RuntimeError, "unknown status 'maybe'"):
            self.tr.issues(refresh=True)

    def test_create_issue_adds_a_local_item_with_the_next_id(self):
        n = self.tr.create_issue("Split part", "Do it.\n\n## Acceptance criteria\n- [ ] y\n", [self.c["tracker"]["labels"]["refine"]])
        self.assertEqual(n, 5)
        i = tracker.make(self.c).get(5)
        self.assertEqual((i["title"], i["labels"]), ("BL-5: Split part", [self.c["tracker"]["labels"]["refine"]]))

    def test_where_line_heads_the_body(self):
        repo = Path(self.c["_root"])
        (repo / "BACKLOG.md").write_text(BACKLOG.replace("Blocked by: BL-1\n", "Blocked by: BL-1\nWhere: `a.py`\n"))
        git(repo, "commit", "-qam", "where")
        git(repo, "push", "-q", "origin", "main")
        self.assertTrue(self.tr.issues(refresh=True)[2]["body"].startswith("Where: `a.py`\n\nText."))
        self.tr.edit_body(2, self.tr.get(2)["body"] + "\nMore.\n")
        self.assertEqual(self.tr.get(2)["body"].count("Where:"), 1)

    def test_trust_line_names_the_file(self):
        from agentkit import trust
        self.assertIn("BACKLOG.md on origin/main", trust.line(self.c))
        self.assertIsNone(trust.problem({**self.c, "tracker": {**self.c["tracker"], "trusted_authors_only": False}}))

    def push(self, text):
        repo = Path(self.c["_root"])
        (repo / "BACKLOG.md").write_text(text)
        git(repo, "commit", "-qam", "edit")
        git(repo, "push", "-q", "origin", "main")

    def test_local_changes_name_what_is_not_in_the_file(self):
        self.assertEqual(self.tr.local_changes(), {"changed": [], "added": [], "clashes": [], "done_not_in_file": [],
                                                   "notes_not_in_file": 0})
        self.tr.set_status(2, "ready", "needs_human")
        self.tr.issue_comment(2, "why")
        self.tr.close(2)  # a draft PR a human finished and merged
        self.tr.create_issue("Part", "x\n\n## Acceptance criteria\n- [ ] y\n")
        got = self.tr.local_changes()
        self.assertEqual((got["changed"], got["added"], got["done_not_in_file"], got["notes_not_in_file"]),
                         (["BL-2"], ["BL-5"], ["BL-2"], 1))

    def test_a_pushed_item_with_the_same_id_does_not_eat_a_local_split(self):
        n = self.tr.create_issue("Part", "x\n\n## Acceptance criteria\n- [ ] y\n")
        self.push(BACKLOG + "\n## BL-5: Someone else's\nStatus: todo\n\n### Done when\n- [ ] z\n")
        self.assertEqual(self.tr.issues(refresh=True)[n]["title"], "BL-5: Someone else's")
        self.assertEqual(self.tr.local_changes()["clashes"], ["BL-5"])
        self.assertIn("BL-5", json.loads(self.tr.overlay_path.read_text())["added"])

    def test_the_committed_split_item_drops_the_local_copy(self):
        self.tr.create_issue("Part", "x\n\n## Acceptance criteria\n- [ ] y\n")
        self.push(BACKLOG + "\n## BL-5: Part\nStatus: todo\n\n### Done when\n- [ ] y\n")
        self.tr.issues(refresh=True)
        self.assertEqual(self.tr.local_changes()["added"], [])

    def test_forge_is_github(self):
        self.assertIsInstance(self.tr.forge, tracker.GitHubForge)
        self.assertNotIsInstance(self.tr.forge, tracker.Tracker)


class Ship(unittest.TestCase):
    """The ticket branch carries the item's final status (and its local notes and body) in BACKLOG.md."""

    def setUp(self):
        self.c = cfg(tempfile.mkdtemp())
        self.tr = markdown(self.c)
        self.repo = Path(self.c["_root"])

    def test_ship_text_sets_status_and_writes_local_changes(self):
        self.tr.set_status(2, "ready", "wip")
        self.tr.issue_comment(2, "a question")
        text = self.tr.ship_text(BACKLOG, 2, failure=None)
        item = {i["id"]: i for i in backlog.parse(text)}["BL-2"]
        self.assertEqual((item["status"], [n["body"] for n in item["notes"]]), ("done", ["a question"]))
        self.assertEqual(backlog.parse(self.tr.ship_text(BACKLOG, 2, failure="x"))[1]["status"], "needs_human")
        self.assertEqual(self.tr.ship_text(text, 2, failure=None).count("a question"), 1)  # shipping again adds nothing

    def test_ship_text_adds_a_local_split_item(self):
        n = self.tr.create_issue("Part", "Do.\n\n## Acceptance criteria\n- [ ] y\n")
        text = self.tr.ship_text(BACKLOG, n, failure=None)
        self.assertEqual([(i["id"], i["status"]) for i in backlog.parse(text)][-1], ("BL-5", "done"))

    def test_config_protects_the_backlog_file(self):
        from agentkit import config
        (self.repo / ".agent").mkdir(exist_ok=True)
        (self.repo / ".agent" / "config.json").write_text(json.dumps({"tracker": {"type": "markdown", "file": "docs/B.md"}}))
        self.assertIn("docs/B.md", config.load(self.repo)["guard"]["protected"])
        (self.repo / ".agent" / "config.json").write_text("{}")
        self.assertNotIn("BACKLOG.md", config.load(self.repo)["guard"]["protected"])

    def test_loop_commits_the_item_and_only_its_own_change_passes_the_protected_check(self):
        from agentkit.loop import Run
        c = {**self.c, "guard": {**self.c["guard"], "protected": [*self.c["guard"]["protected"], "BACKLOG.md"]}}
        git(self.repo, "switch", "-q", "-c", "BL-2-x")
        lp = Loop(c, claude=None, tracker=self.tr)
        run = Run(c, 2)
        run.set(protected={"files": [], "allowed": []})
        lp._ship_item(run, self.repo, self.tr.get(2), failure=None)
        self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=self.repo, capture_output=True,
                                        text=True).stdout.strip(), "")
        self.assertIn("Status: done", subprocess.run(["git", "show", "HEAD:BACKLOG.md"], cwd=self.repo,
                                                     capture_output=True, text=True).stdout)
        lp.upstream = "origin/main"
        self.assertEqual(lp._protected_findings(run, self.repo), [])
        (self.repo / "BACKLOG.md").write_text((self.repo / "BACKLOG.md").read_text() + "\nsneaky\n")
        self.assertEqual([f["file"] for f in lp._protected_findings(run, self.repo)], ["BACKLOG.md"])

    def test_pr_ref_closes_only_a_github_issue(self):
        self.assertEqual(github(self.c).pr_ref(github(self.c).get(2)), "Closes #2")
        self.assertEqual(self.tr.pr_ref(self.tr.get(2)), "Backlog item BL-2 (BACKLOG.md)")

    def test_github_ships_nothing(self):
        self.assertIsNone(github(self.c).shipped_file)


if __name__ == "__main__":
    unittest.main()
