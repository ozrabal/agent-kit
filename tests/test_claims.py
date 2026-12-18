"""#67: claims across machines: claims.py, the GitHub and Markdown trackers' claims, and the loop (skip, race, release)."""
import copy
import io
import json
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import claims  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402
from agentkit.loop import Loop, Run  # noqa: E402
from agentkit.tracker import GitHub, Markdown  # noqa: E402
from fake_tracker import FakeTrackerBase  # noqa: E402
import test_failure_states as fs  # noqa: E402
from test_tracker_pr import FakeGh  # noqa: E402

H = 3600


class Text(unittest.TestCase):
    def test_round_trip(self):
        body = claims.text("laptop", 1000)
        self.assertIn("laptop", body)
        self.assertEqual(claims.parse(body), {"host": "laptop", "ts": 1000, "released": False})

    def test_released_text(self):
        self.assertEqual(claims.parse(claims.text("laptop", 1000, released=True)),
                         {"host": "laptop", "ts": 1000, "released": True})

    def test_other_comment_is_no_claim(self):
        self.assertIsNone(claims.parse("Looks good to me"))
        self.assertIsNone(claims.parse(None))

    def test_host_with_spaces_is_kept_one_word(self):
        self.assertEqual(claims.parse(claims.text("my laptop", 5))["host"], "my-laptop")


class Holder(unittest.TestCase):
    def c(self, host, ts, order, released=False):
        return {"host": host, "ts": ts, "order": order, "released": released}

    def test_no_claims_free(self):
        self.assertIsNone(claims.holder([], "me", now=10 * H, hours=12))

    def test_other_live_claim_holds(self):
        other = self.c("cloud", 9 * H, 1)
        self.assertEqual(claims.holder([other], "me", now=10 * H, hours=12), other)

    def test_my_claim_holds_nothing_against_me(self):
        self.assertIsNone(claims.holder([self.c("me", 9 * H, 1)], "me", now=10 * H, hours=12))

    def test_orphaned_and_released_claims_do_not_hold(self):
        cs = [self.c("cloud", 0, 1), self.c("box", 9 * H, 2, released=True)]
        self.assertIsNone(claims.holder(cs, "me", now=13 * H, hours=12))

    def test_earliest_live_claim_wins_the_race(self):
        mine, theirs = self.c("me", 10 * H, 2), self.c("cloud", 10 * H, 1)
        self.assertEqual(claims.holder([mine, theirs], "me", now=10 * H, hours=12), theirs)
        self.assertIsNone(claims.holder([mine, self.c("cloud", 10 * H, 3)], "me", now=10 * H, hours=12))

    def test_orphaned(self):
        cs = [self.c("cloud", 0, 1), self.c("box", 0, 2, released=True), self.c("me", 12 * H, 3)]
        self.assertEqual(claims.orphaned(cs, now=13 * H, hours=12), [cs[0]])

    def test_host_names_this_machine(self):
        self.assertTrue(claims.host())
        self.assertNotIn(" ", claims.host())


def gh_comments(*bodies):
    return json.dumps({"comments": [{"author": {"login": "bot"}, "body": b, "createdAt": "2026-12-18T10:00:00Z",
                                     "url": f"https://github.com/o/r/issues/5#issuecomment-{100 + i}"}
                                    for i, b in enumerate(bodies)]})


class GitHubClaims(unittest.TestCase):
    def tr(self, answers):
        cfg = copy.deepcopy(DEFAULTS)
        cfg["_root"] = Path(".")
        gh = FakeGh(answers)
        return GitHub(cfg, run=gh), gh

    def test_claims_read_from_marked_comments_in_order(self):
        tr, _ = self.tr({"issue view 5": (0, gh_comments("hi", claims.text("cloud", 7), claims.text("me", 9, True)))})
        self.assertEqual(tr.claims(5), [{"host": "cloud", "ts": 7, "released": False, "order": 101, "id": 101},
                                        {"host": "me", "ts": 9, "released": True, "order": 102, "id": 102}])

    def test_claim_posts_the_marker_and_assigns_best_effort(self):
        tr, gh = self.tr({"issue comment 5": (0, ""), "issue edit 5": (1, "")})
        tr.claim(5, "me", 9)
        self.assertEqual(claims.parse(gh.inputs[0])["host"], "me")
        self.assertIn(["gh", "issue", "edit", "5", "--add-assignee", "@me"], gh.calls)

    def test_claim_over_an_orphan_marks_it_released(self):
        tr, gh = self.tr({"api": (0, "{}"), "issue comment 5": (0, ""), "issue edit 5": (0, "")})
        tr.claim(5, "me", 9, over={"host": "cloud", "ts": 1, "released": False, "order": 101, "id": 101})
        self.assertIn("repos/{owner}/{repo}/issues/comments/101", next(c for c in gh.calls if "api" in c))
        self.assertEqual(claims.parse(gh.inputs[0]), {"host": "cloud", "ts": 1, "released": True})
        self.assertEqual(claims.parse(gh.inputs[1])["host"], "me")

    def test_release_marks_my_open_claims_and_unassigns(self):
        tr, gh = self.tr({"issue view 5": (0, gh_comments(claims.text("cloud", 7, released=True), claims.text("me", 9))),
                          "api": (0, "{}"), "issue edit 5": (0, "")})
        tr.release(5, "me")
        patches = [c for c in gh.calls if "api" in c]
        self.assertEqual(len(patches), 1)
        self.assertIn("repos/{owner}/{repo}/issues/comments/101", patches[0])
        self.assertTrue(claims.parse(gh.inputs[-1])["released"])
        self.assertIn(["gh", "issue", "edit", "5", "--remove-assignee", "@me"], gh.calls)


class FakeClaims(unittest.TestCase):
    def test_in_memory_claims(self):
        tr = FakeTrackerBase()
        tr.claim(3, "me", 5)
        tr.claim(3, "cloud", 6)
        tr.release(3, "me")
        self.assertEqual([(c["host"], c["released"]) for c in tr.claims(3)], [("me", True), ("cloud", False)])
        self.assertEqual(tr.claims(4), [])


class MarkdownClaims(unittest.TestCase):
    """Two clones of one origin: two machines. The claim is a ref on origin (refs/agent-kit/claims/<id>)."""

    def setUp(self):
        from test_tracker_iface import BACKLOG, cfg, git, repo_with
        self.a = repo_with(BACKLOG)
        self.b = self.a.parent / "b"
        git(self.a.parent, "clone", "-q", str(self.a.parent / "origin.git"), "b")

    def md(self, repo):
        from test_tracker_iface import cfg
        c = cfg(repo)
        c["tracker"]["file"] = "BACKLOG.md"
        return Markdown(c)

    def test_claim_seen_from_the_other_clone(self):
        self.md(self.a).claim(2, "laptop", 7)
        got = self.md(self.b).claims(2)
        self.assertEqual([(c["host"], c["ts"], c["released"]) for c in got], [("laptop", 7, False)])
        self.assertEqual(self.md(self.b).claims(3), [])

    def test_second_claim_loses_the_race(self):
        self.md(self.a).claim(2, "laptop", 7)
        self.md(self.b).claim(2, "cloud", 8)  # the ref exists: no error, the first claim stays
        self.assertEqual([c["host"] for c in self.md(self.b).claims(2)], ["laptop"])

    def test_release_deletes_only_my_claim(self):
        self.md(self.a).claim(2, "laptop", 7)
        self.md(self.b).release(2, "cloud")
        self.assertEqual(len(self.md(self.a).claims(2)), 1)
        self.md(self.a).release(2, "laptop")
        self.assertEqual(self.md(self.b).claims(2), [])

    def test_an_orphaned_claim_is_taken_over(self):
        md = self.md(self.a)
        md.claim(2, "laptop", 7)
        self.md(self.b).claim(2, "cloud", 9, over=md.claims(2)[0])
        self.assertEqual([c["host"] for c in md.claims(2)], ["cloud"])

    def test_another_clone_releases_every_claim(self):
        self.md(self.a).claim(2, "laptop", 7)
        self.md(self.b).release(2, None)
        self.assertEqual(self.md(self.a).claims(2), [])


class ReadyTracker(fs.Tracker):
    """Issue 7 is a ready candidate."""

    def __init__(self):
        super().__init__(labels=["ready-for-agent"])

    def candidates(self):
        return [{**self.issue, "key": "#7", "blocked_by": [], "unmet": [], "untrusted": None}]

    def issues(self, refresh=False):
        return {7: self.issue}

    def wip(self):
        return []


class LoopClaims(fs.Repo):
    def setUp(self):
        super().setUp()
        self.cfg["loop"]["claim_host"] = "me"
        self.tr = ReadyTracker()

    def test_a_ticket_claimed_by_another_host_is_skipped(self):
        self.tr.claim(7, "cloud", int(time.time()) - 60)
        lp = self.loop()
        with redirect_stderr(io.StringIO()):
            self.assertEqual(lp.candidates(), [])
            ok, run = self.run_ticket(lp)
        self.assertFalse(ok)
        self.assertIn("claimed by cloud", self.log)
        self.assertIsNone(run["status"])

    def test_an_orphaned_claim_is_shown_and_can_be_taken(self):
        self.tr.claim(7, "cloud", int(time.time()) - 13 * 3600)
        lp = self.loop()
        self.assertEqual([c["number"] for c in lp.candidates()], [7])
        self.assertTrue(any(l.startswith("ORPHAN  #7") and "cloud" in l for l in lp.status_lines()))
        self.run_ticket(lp)
        self.assertEqual([c["host"] for c in self.tr.claims(7) if not c["released"]], [])  # taken, then released
        self.assertIn("me", [c["host"] for c in self.tr.claims(7)])

    def test_a_held_ticket_shows_claimed_in_status(self):
        self.tr.claim(7, "cloud", int(time.time()))
        self.assertTrue(any(l.startswith("CLAIMED #7") for l in self.loop().status_lines()))

    def test_claimed_while_working_and_released_on_failure(self):
        seen = []
        orig = self.claude

        def claude(text, **kw):
            seen.extend((c["host"], c["released"]) for c in self.tr.claims(7))
            return orig(text, **kw)
        lp = Loop(self.cfg, claude=claude, tracker=self.tr, environ={"PATH": "/usr/bin:/bin"})
        ok, run = self.run_ticket(lp)
        self.assertEqual(run["status"], "failed")
        self.assertIn(("me", False), seen)
        self.assertEqual([c["released"] for c in self.tr.claims(7)], [True])

    def test_losing_the_race_releases_and_skips(self):
        tr = self.tr

        class Racer(type(tr)):
            def claim(self, n, host, ts, over=None):
                FakeTrackerBase.claim(self, n, "cloud", ts)  # the other host got there first
                FakeTrackerBase.claim(self, n, host, ts)
        tr.__class__ = Racer
        ok, run = self.run_ticket()
        self.assertFalse(ok)
        self.assertIn("claimed by cloud", self.log)
        self.assertEqual([(c["host"], c["released"]) for c in tr.claims(7)], [("cloud", False), ("me", True)])

    def test_claim_hours_null_turns_claims_off(self):
        self.cfg["loop"]["claim_hours"] = None
        self.tr.claim(7, "cloud", int(time.time()))
        self.assertEqual([c["number"] for c in self.loop().candidates()], [7])

    def test_a_claim_error_skips_the_ticket(self):
        def broken(n, host, ts, over=None):
            raise RuntimeError("command failed (1): git push: network down")
        self.tr.claim = broken
        ok, run = self.run_ticket()
        self.assertFalse(ok)
        self.assertIn("network down", self.log)
        self.assertIsNone(run["status"])

    def test_status_reads_each_tickets_claims_once(self):
        reads = []
        orig = self.tr.claims
        self.tr.claims = lambda n: reads.append(n) or orig(n)
        self.loop().status_lines()
        self.assertEqual(reads, [7])


class ReconcileReleases(unittest.TestCase):
    def test_merged_and_closed_prs_release_the_claim(self):
        for state, status in (("MERGED", "done"), ("CLOSED", "abandoned")):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as d:
                cfg = fs.config(_root=d, loop={"claim_host": "me"})
                Run(cfg, 7).set(key="#7", title="t", status="pr_open", pr="u/1", branch="b")
                tr = fs.Tracker()
                tr.prs["u/1"] = {"state": state}
                tr.claim(7, "me", 1)
                with redirect_stderr(io.StringIO()):
                    Loop(cfg, tracker=tr).reconcile()
                self.assertEqual(Run(cfg, 7)["status"], status)
                self.assertEqual([c["released"] for c in tr.claims(7)], [True])


class ReviewFixes(unittest.TestCase):
    """#67 review: fail closed, errors kept, the winner keeps the assignee, every claim released at the end."""

    def md_fake(self, answers):
        from types import SimpleNamespace
        from test_tracker_iface import cfg

        def run(cmd, cwd=None, check=True, **kw):
            line = " ".join(cmd)
            for k, (code, out, err) in answers.items():
                if k in line:
                    if check and code:
                        raise RuntimeError(f"command failed ({code}): {line}\n{err}")
                    return SimpleNamespace(returncode=code, stdout=out, stderr=err)
            raise AssertionError(line)
        c = cfg(".")
        md = Markdown(c, run=run)
        md.get = lambda n: {"id": "BL-2"}
        return md

    def test_markdown_claims_fail_closed_when_the_claim_cannot_be_read(self):
        md = self.md_fake({"ls-remote": (0, "abc refs/agent-kit/claims/BL-2\n", ""), "fetch": (1, "", "network down")})
        with self.assertRaises(RuntimeError):
            md.claims(2)

    def test_markdown_claim_push_error_is_raised_with_git_output(self):
        md = self.md_fake({"mktree": (0, "t\n", ""), "commit-tree": (0, "c\n", ""),
                           "push": (128, "", "fatal: Authentication failed"), "ls-remote": (0, "", "")})
        with self.assertRaises(RuntimeError) as cm:
            md.claim(2, "me", 1)
        self.assertIn("Authentication failed", str(cm.exception))

    def test_github_release_keeps_the_assignee_while_another_host_holds_it(self):
        cfg = copy.deepcopy(DEFAULTS)
        cfg["_root"] = Path(".")
        gh = FakeGh({"issue view 5": (0, gh_comments(claims.text("cloud", 7), claims.text("me", 9))), "api": (0, "{}"),
                     "issue edit 5": (0, "")})
        GitHub(cfg, run=gh).release(5, "me")
        self.assertNotIn(["gh", "issue", "edit", "5", "--remove-assignee", "@me"], gh.calls)

    def test_release_of_every_host(self):
        tr = FakeTrackerBase()
        tr.claim(3, "me", 5)
        tr.claim(3, "cloud", 6)
        tr.release(3, None)
        self.assertEqual([c["released"] for c in tr.claims(3)], [True, True])

    def test_reconcile_releases_another_hosts_claim(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = fs.config(_root=d, loop={"claim_host": "me"})
            Run(cfg, 7).set(key="#7", title="t", status="pr_open", pr="u/1", branch="b")
            tr = fs.Tracker()
            tr.prs["u/1"] = {"state": "MERGED"}
            tr.claim(7, "cloud", 1)
            with redirect_stderr(io.StringIO()):
                Loop(cfg, tracker=tr).reconcile()
            self.assertEqual([c["released"] for c in tr.claims(7)], [True])



if __name__ == "__main__":
    unittest.main()
