"""Tickets only from trusted authors or labellers, with the body frozen once labelled (#43)."""
import copy
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import doctor, trust  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402
from agentkit.loop import Loop, Run, undone_reason  # noqa: E402
from agentkit.tracker import GitHub  # noqa: E402
from fake_tracker import FakeTrackerBase  # noqa: E402

TRUSTED = ["OWNER", "MEMBER", "COLLABORATOR"]
READY = "ready-for-agent"


def facts(assoc="NONE", labelled=(), edits=()):
    return {"author": "outsider", "association": assoc,
            "labelled": [{"label": READY, "actor": a, "association": s, "at": t} for a, s, t in labelled],
            "edits": [{"editor": e, "association": s, "at": t} for e, s, t in edits]}


class Verdict(unittest.TestCase):
    def test_untrusted_author_labelled_by_untrusted_actor_is_refused(self):
        f = facts("NONE", labelled=[("bot", "NONE", "2026-12-01T10:00:00Z")])
        self.assertEqual(trust.verdict(f, TRUSTED, READY), trust.UNTRUSTED_AUTHOR)

    def test_untrusted_author_labelled_by_trusted_actor_is_taken(self):
        f = facts("NONE", labelled=[("maint", "COLLABORATOR", "2026-12-01T10:00:00Z")])
        self.assertIsNone(trust.verdict(f, TRUSTED, READY))

    def test_trusted_author_is_taken(self):
        self.assertIsNone(trust.verdict(facts("MEMBER"), TRUSTED, READY))

    def test_only_the_last_ready_labelling_vouches(self):
        f = facts("NONE", labelled=[("maint", "OWNER", "2026-12-01T10:00:00Z"),
                                    ("bot", "NONE", "2026-12-02T10:00:00Z")])
        self.assertEqual(trust.verdict(f, TRUSTED, READY), trust.UNTRUSTED_AUTHOR)

    def test_other_labels_do_not_vouch(self):
        f = facts("NONE")
        f["labelled"] = [{"label": "bug", "actor": "maint", "association": "OWNER", "at": "2026-12-01T10:00:00Z"}]
        self.assertEqual(trust.verdict(f, TRUSTED, READY), trust.UNTRUSTED_AUTHOR)

    def test_untrusted_edit_after_labelling_freezes_the_body(self):
        f = facts("NONE", labelled=[("maint", "OWNER", "2026-12-01T10:00:00Z")],
                  edits=[("outsider", "NONE", "2026-12-01T11:00:00Z")])
        self.assertEqual(trust.verdict(f, TRUSTED, READY), trust.EDITED)

    def test_untrusted_edit_before_labelling_is_fine(self):
        f = facts("NONE", labelled=[("maint", "OWNER", "2026-12-01T10:00:00Z")],
                  edits=[("outsider", "NONE", "2026-12-01T09:00:00Z")])
        self.assertIsNone(trust.verdict(f, TRUSTED, READY))

    def test_trusted_edit_after_labelling_is_fine(self):
        """refine --apply edits the body as the kit's (trusted) gh user."""
        f = facts("NONE", labelled=[("maint", "OWNER", "2026-12-01T10:00:00Z")],
                  edits=[("maint", "OWNER", "2026-12-01T11:00:00Z")])
        self.assertIsNone(trust.verdict(f, TRUSTED, READY))

    def test_untrusted_title_rename_after_labelling_freezes_too(self):
        f = facts("NONE", labelled=[("maint", "OWNER", "2026-12-01T10:00:00Z")])
        f["renames"] = [{"actor": "outsider", "association": "NONE", "at": "2026-12-01T11:00:00Z"}]
        self.assertEqual(trust.verdict(f, TRUSTED, READY), trust.EDITED)

    def test_no_labelling_found_counts_every_untrusted_edit(self):
        """The ready label is on the issue but its event is not in the timeline page: fail closed."""
        f = facts("OWNER", edits=[("outsider", "NONE", "2026-12-01T11:00:00Z")])
        self.assertEqual(trust.verdict(f, TRUSTED, READY), trust.EDITED)


class ActorAssociation(unittest.TestCase):
    def test_permission_maps_to_an_association(self):
        cases = {("o", "o", "admin"): "OWNER", ("m", "o", "admin"): "COLLABORATOR",
                 ("m", "o", "maintain"): "COLLABORATOR", ("m", "o", "write"): "COLLABORATOR",
                 ("m", "o", "triage"): "NONE", ("m", "o", "read"): "NONE", ("m", "o", None): "NONE"}
        for (login, owner, perm), want in cases.items():
            self.assertEqual(trust.actor_association(login, owner, perm), want, (login, owner, perm))


class FakeGh:
    """Answers gh commands from a table keyed by a substring of the joined command: (exit code, stdout)."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, cmd, cwd=None, check=True, **kw):
        self.calls.append(cmd)
        line = " ".join(cmd)
        for key, (code, stdout) in self.answers.items():
            if key in line:
                if check and code:
                    raise RuntimeError(f"command failed ({code})")
                return SimpleNamespace(returncode=code, stdout=stdout, stderr="")
        raise AssertionError(f"unexpected command: {line}")


def gql(author="outsider", assoc="NONE", labelled=(), edits=(), owner="maint", renames=()):
    issue = {"author": {"login": author}, "authorAssociation": assoc,
             "timelineItems": {"nodes": [{"createdAt": t, "actor": {"login": a}, "label": {"name": l}}
                                         for l, a, t in labelled]
                                        + [{"createdAt": t, "actor": {"login": a}} for a, t in renames]},
             "userContentEdits": {"nodes": [{"editedAt": t, "editor": {"login": e}} for e, t in edits]}}
    return json.dumps({"data": {"repository": {"owner": {"login": owner}, "issue": issue}}})


def listing(*nums, ready=READY):
    return json.dumps([{"number": n, "title": f"T{n}", "labels": [{"name": ready}], "state": "OPEN", "body": "",
                        "updatedAt": "2026-12-01T12:00:00Z"} for n in nums])


def tracker(answers, **over):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["_root"] = "."
    cfg["tracker"]["labels"]["ready"] = READY
    cfg["tracker"].update(over)
    fake = FakeGh(answers)
    return GitHub(cfg, run=fake), fake


def perm(p):
    return 0, json.dumps({"permission": p})


class TrackerFacts(unittest.TestCase):
    def test_label_actor_and_editor_resolved_through_the_permission_api(self):
        t, fake = tracker({"graphql": (0, gql(labelled=[(READY, "helper", "2026-12-01T10:00:00Z")],
                                              edits=[("outsider", "2026-12-01T11:00:00Z")])),
                           "collaborators/helper/permission": perm("write")})
        f = t.trust_facts(7)
        self.assertEqual(f["labelled"], [{"label": READY, "actor": "helper", "association": "COLLABORATOR",
                                          "at": "2026-12-01T10:00:00Z"}])
        self.assertEqual(f["edits"], [{"editor": "outsider", "association": "NONE", "at": "2026-12-01T11:00:00Z"}])
        self.assertFalse(any("collaborators/outsider" in " ".join(c) for c in fake.calls))  # the author's own

    def test_repo_owner_and_unknown_users(self):
        t, _ = tracker({"graphql": (0, gql(labelled=[(READY, "maint", "2026-12-01T10:00:00Z"),
                                                     (READY, "bot", "2026-12-01T10:30:00Z")])),
                        "collaborators/maint/permission": perm("admin"),
                        "collaborators/bot/permission": (1, json.dumps({"message": "bot is not a user",
                                                                         "status": "404"}))})
        self.assertEqual([e["association"] for e in t.trust_facts(7)["labelled"]], ["OWNER", "NONE"])

    def test_title_renames_are_facts(self):
        t, _ = tracker({"graphql": (0, gql(labelled=[(READY, "maint", "2026-12-01T10:00:00Z")],
                                           renames=[("outsider", "2026-12-01T11:00:00Z")])),
                        "collaborators/maint/permission": perm("admin")})
        self.assertEqual(t.trust_facts(7)["renames"], [{"actor": "outsider", "association": "NONE",
                                                        "at": "2026-12-01T11:00:00Z"}])

    def test_a_failed_permission_call_fails_the_check_not_the_user(self):
        """Only a 404 means "no access": a network or auth error must not turn a maintainer into NONE."""
        t, _ = tracker({"issue list": (0, listing(7)),
                        "graphql": (0, gql(labelled=[(READY, "helper", "2026-12-01T10:00:00Z")])),
                        "collaborators/helper/permission": (1, "")})
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(t.candidates()[0]["untrusted"], trust.FAILED)
        self.assertIn("trust: #7 check failed", err.getvalue())

    def test_candidates_carry_the_reason(self):
        t, _ = tracker({"issue list": (0, listing(7)),
                        "graphql": (0, gql(labelled=[(READY, "bot", "2026-12-01T10:00:00Z")])),
                        "collaborators/bot/permission": perm("read")})
        self.assertEqual([c["untrusted"] for c in t.candidates()], [trust.UNTRUSTED_AUTHOR])

    def test_vouched_candidate_is_trusted(self):
        t, _ = tracker({"issue list": (0, listing(7)),
                        "graphql": (0, gql(labelled=[(READY, "maint", "2026-12-01T10:00:00Z")])),
                        "collaborators/maint/permission": perm("admin")})
        self.assertEqual([c["untrusted"] for c in t.candidates()], [None])

    def test_checked_once_per_issue_version(self):
        t, fake = tracker({"issue list": (0, listing(7)), "graphql": (0, gql(assoc="OWNER"))})
        t.candidates()
        t.issues(refresh=True)
        t.candidates()
        self.assertEqual(sum("graphql" in c for c in fake.calls), 1)

    def test_failed_query_fails_closed(self):
        t, _ = tracker({"issue list": (0, listing(7)), "graphql": (1, "boom")})
        with redirect_stderr(io.StringIO()):
            self.assertEqual(t.candidates()[0]["untrusted"], trust.FAILED)

    def test_off_restores_the_old_behaviour(self):
        t, fake = tracker({"issue list": (0, listing(7))}, trusted_authors_only=False)
        self.assertEqual(t.candidates()[0]["untrusted"], None)
        self.assertFalse(any("graphql" in c for c in fake.calls))


class TrustTracker(FakeTrackerBase):
    """The tracker methods pick/status use, with a trust reason per issue; records GitHub writes."""

    def __init__(self, issues):
        self.iss = {i["number"]: {"labels": [READY], "state": "OPEN", "body": "", "untrusted": None, **i}
                    for i in issues}
        self.writes = []

    def issues(self, refresh=False):
        return self.iss

    def get(self, n):
        return self.iss[n]

    def key(self, i):
        return f"#{i['number']}"

    def blockers(self, i):
        return []

    def is_done(self, i):
        return False

    def untrusted(self, i):
        return self.iss[i["number"]]["untrusted"]

    def candidates(self):
        return [{**i, "key": self.key(i), "blocked_by": [], "unmet": []} for _, i in sorted(self.iss.items())
                if i["state"] == "OPEN" and READY in i["labels"]]

    def set_status(self, n, old, new):
        self.writes.append(("label", n, old, new))
        self.iss[n]["labels"] = [l for l in self.iss[n]["labels"] if l != READY] + ["needs-refinement"]

    def issue_comment(self, n, body):
        self.writes.append(("comment", n, body))


class LoopTrust(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg["_root"] = self.tmp.name
        self.cfg["tracker"]["labels"]["ready"] = READY
        self.cfg["loop"]["refine"] = "off"
        self.tr = TrustTracker([{"number": 1, "title": "Outsider", "untrusted": trust.UNTRUSTED_AUTHOR},
                                {"number": 2, "title": "Edited", "untrusted": trust.EDITED},
                                {"number": 3, "title": "Fine"}])
        self.lp = Loop(self.cfg, claude=None, tracker=self.tr, environ={"PATH": "/bin"})

    def quiet(self, fn, *a, **kw):
        err = io.StringIO()
        with redirect_stderr(err):
            res = fn(*a, **kw)
        return res, err.getvalue()

    def test_dry_pick_skips_untrusted_and_says_why(self):
        got, err = self.quiet(self.lp.pick, dry=True)
        self.assertEqual(got["number"], 3)
        self.assertIn("#1 not taken: untrusted author", err)
        self.assertIn("#2 not taken: body or title edited after labelling", err)
        self.assertEqual(self.tr.writes, [])

    def test_edited_body_gets_a_comment_and_the_refine_label(self):
        got, _ = self.quiet(self.lp.pick)
        self.assertEqual(got["number"], 3)
        self.assertEqual(self.tr.writes[0], ("label", 2, "ready", "refine"))
        self.assertEqual(self.tr.writes[1][:2], ("comment", 2))
        self.assertIn("body or title edited after labelling", self.tr.writes[1][2])
        self.assertNotIn(1, [w[1] for w in self.tr.writes])  # untrusted author: skipped quietly

    def test_status_shows_the_reason(self):
        lines = self.lp.status_lines()
        self.assertIn("UNTRUSTED #1 Outsider: untrusted author", lines)
        self.assertIn("UNTRUSTED #2 Edited: body or title edited after labelling", lines)
        self.assertIn("READY   #3 Fine", lines)

    def test_explicit_ticket_is_checked_unless_resuming(self):
        got, err = self.quiet(self.lp.pick, 1)
        self.assertIsNone(got)
        self.assertIn("#1 not taken: untrusted author", err)
        Run(self.cfg, 1).set(status="implementing")
        self.assertEqual(self.quiet(self.lp.pick, 1)[0]["number"], 1)

    def test_a_scoped_run_names_the_reason(self):
        self.assertEqual(undone_reason([READY], self.cfg["tracker"]["labels"], False, [], None, [], trust.EDITED),
                         trust.EDITED)


class Visible(unittest.TestCase):
    def cfg(self, on=True, trusted=TRUSTED):
        c = copy.deepcopy(DEFAULTS)
        c["tracker"]["trusted_authors_only"], c["pr"]["trusted_associations"] = on, list(trusted)
        return c

    def check(self, c):
        return doctor.check_trust(doctor.Ctx(c, None, None, None))[0]

    def test_dry_run_line(self):
        self.assertEqual(trust.line(self.cfg()), "tickets only by or labelled ready by OWNER, MEMBER, "
                                                 "COLLABORATOR; body and title frozen once labelled")
        self.assertIn("off", trust.line(self.cfg(on=False)))

    def test_doctor_ok_with_the_rule(self):
        r = self.check(self.cfg())
        self.assertEqual((r["ok"], r["warn"]), (True, False))
        self.assertIn("OWNER, MEMBER, COLLABORATOR", r["hint"])

    def test_doctor_warns_when_off(self):
        r = self.check(self.cfg(on=False))
        self.assertTrue(r["warn"])
        self.assertIn("tracker.trusted_authors_only", r["hint"])

    def test_doctor_warns_when_nobody_is_trusted(self):
        r = self.check(self.cfg(trusted=()))
        self.assertTrue(r["warn"])
        self.assertIn("pr.trusted_associations", r["hint"])

    def test_dry_run_logs_the_line(self):
        c = copy.deepcopy(DEFAULTS)
        with tempfile.TemporaryDirectory() as d:
            c["_root"] = d
            c["loop"]["refine"] = "off"
            lp = Loop(c, claude=None, tracker=TrustTracker([]), environ={"PATH": "/bin"})
            err = io.StringIO()
            with redirect_stderr(err):
                lp.run(dry=True)
        self.assertIn(f"trust: {trust.line(c)}", err.getvalue())


if __name__ == "__main__":
    unittest.main()
