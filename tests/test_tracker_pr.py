"""GitHub tracker PR methods (comments, checks, logs, replies) against a fake gh runner.
Run: python3 -m unittest tests.test_tracker_pr"""
import copy
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit.config import DEFAULTS  # noqa: E402
from agentkit.tracker import GitHub, pr_number  # noqa: E402

INLINE = [{"id": 11, "user": {"login": "alice"}, "author_association": "OWNER", "path": "todo/store.py", "line": 7, "original_line": 6,
           "body": "rename x", "created_at": "2026-11-23T10:00:00Z", "diff_hunk": "@@ -1,3 +1,4 @@\n+x = 1",
           "in_reply_to_id": None},
          {"id": 12, "user": {"login": "bob"}, "path": "todo/cli.py", "line": None, "original_line": 3,
           "body": "outdated", "created_at": "2026-11-23T10:01:00Z", "diff_hunk": "@@", "in_reply_to_id": None}]
REVIEWS = [{"id": 21, "user": {"login": "alice"}, "body": "overall fine", "state": "COMMENTED",
            "submitted_at": "2026-11-23T10:02:00Z"}]
ISSUE = [{"id": 31, "user": {"login": "carol"}, "body": "also update README", "created_at": "2026-11-23T10:03:00Z"}]
def threads(*nodes):
    return {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": list(nodes)}}}}}


THREADS = [threads({"isResolved": False, "comments": {"nodes": [{"databaseId": 11}]}}),  # two pages
           threads({"isResolved": True, "comments": {"nodes": [{"databaseId": 12}]}})]


class FakeGhStderr:
    """gh --paginate: a failed call prints its error on stderr only."""

    def __init__(self, answers):
        self.answers = answers

    def __call__(self, cmd, cwd=None, check=True, **kw):
        line = " ".join(cmd)
        for key, (code, stderr) in self.answers.items():
            if key in line:
                return SimpleNamespace(returncode=code, stdout="", stderr=stderr)
        raise AssertionError(f"unexpected command: {line}")


class FakeGh:
    """Answers gh commands from a table keyed by a substring of the joined command."""

    def __init__(self, answers):
        self.answers, self.calls, self.inputs = answers, [], []

    def __call__(self, cmd, cwd=None, check=True, **kw):
        self.calls.append(cmd)
        if kw.get("input") is not None:  # issue bodies go on stdin
            self.inputs.append(kw["input"])
        line = " ".join(cmd)
        for key, (code, stdout) in self.answers.items():
            if key in line:
                if check and code:
                    raise RuntimeError(f"command failed ({code})")
                return SimpleNamespace(returncode=code, stdout=stdout, stderr="")
        raise AssertionError(f"unexpected command: {line}")


def gh(answers):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["_root"] = "."
    fake = FakeGh(answers)
    return GitHub(cfg, run=fake), fake


class Comments(unittest.TestCase):
    def test_merges_three_sources_with_resolution(self):
        t, _ = gh({"pulls/5/comments": (0, json.dumps([INLINE])), "pulls/5/reviews": (0, json.dumps([REVIEWS])),
                   "issues/5/comments": (0, json.dumps([ISSUE])), "graphql": (0, json.dumps(THREADS))})
        got = {c["id"]: c for c in t.pr_review_comments(5)}
        self.assertEqual(got[11], {"id": 11, "kind": "inline", "author": "alice", "path": "todo/store.py", "line": 7,
                                   "body": "rename x", "created_at": "2026-11-23T10:00:00Z", "resolved": False,
                                   "diff_hunk": "@@ -1,3 +1,4 @@\n+x = 1", "in_reply_to": None,
                                   "association": "OWNER"})
        self.assertEqual((got[12]["line"], got[12]["resolved"]), (3, True))  # outdated: original_line
        self.assertEqual((got[21]["kind"], got[21]["path"], got[21]["created_at"]), ("review", None, "2026-11-23T10:02:00Z"))
        self.assertEqual((got[31]["kind"], got[31]["author"], got[31]["resolved"]), ("issue", "carol", False))
        self.assertIsNone(got[31]["association"])  # missing: never trusted


class Checks(unittest.TestCase):
    def test_checks_with_head_sha_and_failed_run_ids(self):
        checks = [{"name": "test", "bucket": "fail", "state": "FAILURE", "link": "https://github.com/o/r/actions/runs/901/job/5"},
                  {"name": "lint", "bucket": "pass", "state": "SUCCESS", "link": "https://github.com/o/r/actions/runs/902/job/6"},
                  {"name": "ext", "bucket": "fail", "state": "FAILURE", "link": "https://ci.example/x"}]
        t, _ = gh({"pr view 5": (0, json.dumps({"headRefOid": "abc123"})), "pr checks 5": (1, json.dumps(checks))})
        res = t.pr_checks(5)
        self.assertEqual(res["sha"], "abc123")
        self.assertEqual([c["name"] for c in res["checks"]], ["test", "lint", "ext"])
        self.assertEqual(res["failed_runs"], [901])

    def test_no_checks_reported(self):
        t, _ = gh({"pr view 5": (0, json.dumps({"headRefOid": "abc123"})), "pr checks 5": (1, "")})
        self.assertEqual(t.pr_checks(5), {"sha": "abc123", "checks": [], "failed_runs": []})

    def test_failed_log(self):
        t, fake = gh({"run view 901": (0, "test\tstep\tFAIL: x\n")})
        self.assertEqual(t.failed_log(901), "test\tstep\tFAIL: x\n")
        self.assertIn("--log-failed", fake.calls[0])


class Posting(unittest.TestCase):
    def test_reply_to_inline_comment(self):
        t, fake = gh({"pulls/5/comments/11/replies": (0, "{}")})
        t.reply(5, 11, "done")
        self.assertIn("body=done", fake.calls[0])
        self.assertIn("POST", fake.calls[0])

    def test_comment_on_pr(self):
        t, fake = gh({"pr comment 5": (0, "")})
        t.comment(5, "hello")
        self.assertEqual(fake.calls[0][-2:], ["--body", "hello"])


class PrNumber(unittest.TestCase):
    def test_from_url_or_number(self):
        self.assertEqual(pr_number("https://github.com/o/r/pull/42"), 42)
        self.assertEqual(pr_number(7), 7)



class Issues(unittest.TestCase):
    """Issue writes used by refine: bodies go on stdin (`-F -`), so no temp files and no argv length limit."""

    def test_create_issue_returns_number_from_url(self):
        t, fake = gh({"issue create": (0, "Creating issue\nhttps://github.com/o/r/issues/301\n")})
        t._cache = {}  # issues already listed
        self.assertEqual(t.create_issue("Better help", "body text", ["needs-refinement"]), 301)
        self.assertEqual(fake.calls[0], ["gh", "issue", "create", "--title", "Better help", "--body-file", "-",
                                         "--label", "needs-refinement"])
        self.assertEqual(fake.inputs[0], "body text")
        self.assertEqual(t.get(301)["labels"], ["needs-refinement"])  # cached, no extra gh call

    def test_issue_comments(self):
        raw = {"comments": [{"author": {"login": "ozrabal"}, "authorAssociation": "OWNER", "body": "hi",
                             "createdAt": "2026-11-24T10:00:00Z"}, {"author": None, "body": "ghost"}]}
        t, fake = gh({"issue view 158 --json comments": (0, json.dumps(raw))})
        self.assertEqual(t.issue_comments(158), [
            {"author": "ozrabal", "association": "OWNER", "body": "hi", "created_at": "2026-11-24T10:00:00Z"},
            {"author": None, "association": None, "body": "ghost", "created_at": None}])

    def test_comment_on_issue_and_edit_body(self):
        t, fake = gh({"issue comment": (0, ""), "issue edit": (0, "")})
        t._cache = {158: {"number": 158, "body": "old", "labels": [], "state": "OPEN", "title": "t"}}
        t.issue_comment(158, "proposal")
        t.edit_body(158, "new body")
        self.assertEqual(fake.calls, [["gh", "issue", "comment", "158", "--body-file", "-"],
                                      ["gh", "issue", "edit", "158", "--body-file", "-"]])
        self.assertEqual(fake.inputs, ["proposal", "new body"])
        self.assertEqual(t.get(158)["body"], "new body")

    def test_comments_return_the_url_gh_prints(self):
        url = "https://github.com/o/r/issues/158#issuecomment-9"
        t, _ = gh({"issue comment": (0, url + "\n"), "pr comment": (0, "https://github.com/o/r/pull/5#issuecomment-8\n")})
        self.assertEqual(t.issue_comment(158, "x"), url)
        self.assertEqual(t.comment(5, "y"), "https://github.com/o/r/pull/5#issuecomment-8")
        t, _ = gh({"issue comment": (0, "")})
        self.assertIsNone(t.issue_comment(158, "x"))

    def test_pr_body_is_the_live_body(self):
        t, fake = gh({"pr view 5 --json body": (0, json.dumps({"body": "edited"}))})
        self.assertEqual(t.pr_body("https://github.com/o/r/pull/5"), "edited")

    def test_issues_carry_their_url(self):
        from agentkit.tracker import ISSUE_FIELDS
        self.assertIn("url", ISSUE_FIELDS.split(","))

    def test_close_with_reason(self):
        t, fake = gh({"issue close": (0, "")})
        t._cache = {158: {"number": 158, "body": "", "labels": [], "state": "OPEN", "title": "t"}}
        t.close(158, reason="not planned")
        self.assertEqual(fake.calls, [["gh", "issue", "close", "158", "--reason", "not planned"]])
        self.assertEqual(t.get(158)["state"], "CLOSED")

    def test_set_status_from_refine_label(self):
        t, fake = gh({"issue edit": (0, "")})
        t._cache = {158: {"number": 158, "body": "", "labels": ["ready-for-agent"], "state": "OPEN", "title": "t"}}
        t.set_status(158, "ready", "refine")
        self.assertEqual(fake.calls, [["gh", "issue", "edit", "158", "--add-label", "needs-refinement",
                                       "--remove-label", "ready-for-agent"]])


class RemoveLabel(unittest.TestCase):
    def test_only_when_present(self):
        t, fake = gh({"issue edit": (0, "")})
        t._cache = {158: {"number": 158, "body": "", "labels": ["needs-refinement"], "state": "OPEN", "title": "t"}}
        t.remove_label(158, "refine")
        t.remove_label(158, "refine")
        self.assertEqual(fake.calls, [["gh", "issue", "edit", "158", "--remove-label", "needs-refinement"]])


class OpenPrFiles(unittest.TestCase):
    """#48: the files each open PR touches (stale-ticket overlap), one gh call per issue-list refresh."""
    PRS = [{"number": 3, "headRefName": "a", "files": [{"path": "todo/store.py", "additions": 1, "deletions": 0}],
            "closingIssuesReferences": [{"number": 7}]},
           {"number": 4, "headRefName": "b", "files": []}]

    def test_number_branch_and_paths(self):
        t, fake = gh({"pr list --state open": (0, json.dumps(self.PRS)), "issue list": (0, "[]")})
        self.assertEqual(t.open_pr_files(), [{"number": 3, "branch": "a", "files": ["todo/store.py"], "closes": [7]},
                                             {"number": 4, "branch": "b", "files": [], "closes": []}])
        self.assertIn("number,headRefName,files,closingIssuesReferences", " ".join(fake.calls[0]))

    def test_cached_until_the_issue_list_is_refreshed(self):
        t, fake = gh({"pr list --state open": (0, json.dumps(self.PRS)), "issue list": (0, "[]")})
        t.open_pr_files()
        t.open_pr_files()
        t.issues(refresh=True)
        t.open_pr_files()
        self.assertEqual(sum("pr list" in " ".join(c) for c in fake.calls), 2)


RULES = [{"type": "pull_request", "parameters": {"required_approving_review_count": 1}},
         {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "check"}]}}]
NOT_FOUND = json.dumps({"message": "Branch not protected", "status": "404"})


class BaseProtection(unittest.TestCase):
    def test_rulesets_give_required_checks_and_reviews(self):
        t, _ = gh({"rules/branches/main": (0, json.dumps([RULES])), "branches/main/protection": (1, NOT_FOUND)})
        p = t.base_protection("main")
        self.assertEqual((p["readable"], p["required_checks"], p["required_reviews"]), (True, ["check"], 1))
    def test_classic_protection_counts(self):
        classic = {"required_status_checks": {"contexts": ["ci", "check"]},
                   "required_pull_request_reviews": {"required_approving_review_count": 2}}
        t, _ = gh({"rules/branches/main": (0, "[]"), "branches/main/protection": (0, json.dumps(classic))})
        p = t.base_protection("main")
        self.assertEqual((p["readable"], p["required_checks"], p["required_reviews"]), (True, ["check", "ci"], 2))

    def test_unprotected_base_is_readable_with_no_checks(self):
        t, _ = gh({"rules/branches/main": (0, "[]"), "branches/main/protection": (1, NOT_FOUND)})
        self.assertEqual(t.base_protection("main"),
                         {"readable": True, "required_checks": [], "required_reviews": 0, "warning": "", "note": ""})

    def test_no_permission_is_a_warning_not_a_crash(self):
        denied = json.dumps({"message": "Must have admin rights to Repository.", "status": "403"})
        t, _ = gh({"rules/branches/main": (0, "[]"), "branches/main/protection": (1, denied)})
        p = t.base_protection("main")
        self.assertFalse(p["readable"])
        self.assertIn("admin rights", p["warning"])

    def test_output_that_is_not_json_is_a_warning(self):
        t, _ = gh({"rules/branches/main": (0, "<html>"), "branches/main/protection": (1, NOT_FOUND)})
        p = t.base_protection("main")
        self.assertFalse(p["readable"])
        self.assertIn("no JSON", p["warning"])

    def test_paginated_errors_on_stderr_are_recognised(self):
        cfg = copy.deepcopy(DEFAULTS)
        cfg["_root"] = "."
        upgrade = "gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)"
        t = GitHub(cfg, run=FakeGhStderr({"rules/branches/main": (1, upgrade),
                                          "branches/main/protection": (1, "gh: Branch not protected (HTTP 404)")}))
        p = t.base_protection("main")
        self.assertEqual((p["readable"], p["warning"]), (True, ""))
        self.assertIn("plan", p["note"])

    def test_no_matching_ruleset_404_is_not_a_warning(self):
        t, _ = gh({"rules/branches/main": (1, NOT_FOUND), "branches/main/protection": (1, NOT_FOUND)})
        self.assertTrue(t.base_protection("main")["readable"])
    def test_plan_without_protection_means_unprotected(self):
        upgrade = json.dumps({"message": "Upgrade to GitHub Pro or make this repository public to enable this feature.",
                              "status": "403"})
        t, _ = gh({"rules/branches/main": (1, upgrade), "branches/main/protection": (1, upgrade)})
        p = t.base_protection("main")
        self.assertEqual((p["readable"], p["required_checks"]), (True, []))
        self.assertIn("plan", p["note"])


if __name__ == "__main__":
    unittest.main()
