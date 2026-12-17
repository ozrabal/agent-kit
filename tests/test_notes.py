"""#63: a lifecycle for knowledge notes (status, superseded_by, expires, refs, verified)."""
import copy
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import kb, notes  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402

TODAY = date(2026, 12, 17)


class Meta(unittest.TestCase):
    def test_bullet_without_comment_is_active(self):
        text, meta = notes.split("Run migrations first (E1)")
        self.assertEqual((text, meta), ("Run migrations first (E1)", {}))
        self.assertEqual(notes.status(meta, TODAY), notes.ACTIVE)

    def test_inline_comment_fields(self):
        text, meta = notes.split("Use x (E1) <!-- status: superseded; superseded_by: gotchas#2; "
                                 "refs: a.py, src/b.py; verified: 2026-12-01 -->")
        self.assertEqual(text, "Use x (E1)")
        self.assertEqual(meta, {"status": "superseded", "superseded_by": "gotchas#2",
                                "refs": ["a.py", "src/b.py"], "verified": "2026-12-01"})
        self.assertEqual(notes.status(meta, TODAY), notes.SUPERSEDED)

    def test_expires(self):
        self.assertEqual(notes.status({"expires": "2026-12-16"}, TODAY), notes.EXPIRED)
        self.assertEqual(notes.status({"expires": "2026-12-17"}, TODAY), notes.ACTIVE)
        self.assertEqual(notes.status({"expires": "soon"}, TODAY), notes.ACTIVE)  # unreadable date: kept

    def test_render_round_trips(self):
        line = notes.render("Use x (E1)", {"status": "superseded", "refs": ["a.py", "b.py"]})
        self.assertEqual(line, "Use x (E1) <!-- status: superseded; refs: a.py, b.py -->")
        self.assertEqual(notes.split(line), ("Use x (E1)", {"status": "superseded", "refs": ["a.py", "b.py"]}))
        self.assertEqual(notes.render("plain", {}), "plain")

    def test_rule_frontmatter_refs_as_list(self):
        meta = notes.rule_meta({"status": "active", "refs": "a.py"})
        self.assertEqual(meta["refs"], ["a.py"])


class Verify(unittest.TestCase):
    def test_mark_names_the_first_changed_ref(self):
        changed = lambda path, since: path == "b.py"
        meta = {"refs": ["a.py", "b.py"], "verified": "2026-12-01"}
        self.assertEqual(notes.verify_mark(meta, changed), " (verify: b.py changed since 2026-12-01)")

    def test_no_mark_without_verified_or_refs_or_change(self):
        yes = lambda path, since: True
        self.assertEqual(notes.verify_mark({"refs": ["a.py"]}, yes), "")
        self.assertEqual(notes.verify_mark({"verified": "2026-12-01"}, yes), "")
        self.assertEqual(notes.verify_mark({"refs": ["a.py"], "verified": "2026-12-01"}, lambda p, s: False), "")


def note(text, file="gotchas.md", line=3, **meta):
    return {"file": file, "line": line, "text": text, "meta": notes.rule_meta(meta)}


class Garden(unittest.TestCase):
    def find(self, items, exists=lambda p: True, changed=lambda p, s: False):
        return [(f["kind"], f["text"], f["detail"]) for f in notes.garden(items, TODAY, exists, changed)]

    def test_each_category(self):
        items = [note("old one", expires="2026-01-01"),
                 note("code moved", refs="gone.py, gone2.py", verified="2026-12-01"),
                 note("code changed", refs="a.py", verified="2026-12-01"),
                 note("Always run the migrations before tests", line=4),
                 note("Always run the migrations before the tests", line=5),
                 note("already dead", status="superseded"),
                 note("fine", refs="a.py, gone.py")]
        found = self.find(items, exists=lambda p: not p.startswith("gone"), changed=lambda p, s: p == "a.py")
        self.assertEqual(found, [
            ("expired", "old one", "expired 2026-01-01"),
            ("orphaned", "code moved", "refs gone: gone.py, gone2.py"),
            ("stale", "code changed", "a.py changed since 2026-12-01"),
            ("duplicate", "Always run the migrations before the tests", "near-duplicate of gotchas.md:4"),
        ])

    def test_old_notes_without_fields_are_only_checked_for_duplicates(self):
        self.assertEqual(self.find([note("a"), note("b", line=4)]), [])

    def test_render(self):
        f = notes.garden([note("old one", expires="2026-01-01")], TODAY, lambda p: True, lambda p, s: False)
        text = notes.render_garden(f)
        self.assertIn("expired (1)", text)
        self.assertIn("gotchas.md:3 old one: expired 2026-01-01", text)
        self.assertEqual(notes.render_garden([]), "kb garden: nothing to tidy")


class Marks(unittest.TestCase):
    def test_bullet_lines_marked_by_kind_stale_untouched(self):
        text = "# G\n\n- a <!-- expires: 2000-01-01 -->\n- b\n- c <!-- refs: x.py; verified: 2026-12-01 -->\n- b again\n"
        found = [{**note("a", line=3), "kind": "expired"}, {**note("c", line=5), "kind": "stale"},
                 {**note("b again", line=6), "kind": "duplicate", "of": note("b", line=4)}]
        self.assertEqual(notes.apply_bullets(text, found).splitlines(), [
            "# G", "", "- a <!-- status: superseded; expires: 2000-01-01 -->", "- b",
            "- c <!-- refs: x.py; verified: 2026-12-01 -->",
            "- b again <!-- status: superseded; superseded_by: gotchas.md:4 -->"])

    def test_a_moved_line_is_left_alone(self):
        found = [{**note("a", line=3), "kind": "expired"}]
        text = "# G\n\n- inserted above\n- a <!-- expires: 2000-01-01 -->\n"
        self.assertEqual(notes.apply_bullets(text, found), text)

    def test_rule_frontmatter(self):
        f = {**note("r", file="rules/r.md", line=None), "kind": "orphaned"}
        self.assertEqual(notes.apply_rule("---\nsummary: r\nrefs: a.py\n---\nBODY\n", f),
                         "---\nsummary: r\nrefs: a.py\nstatus: superseded\n---\nBODY\n")
        self.assertEqual(notes.apply_rule("---\nstatus: active\n---\nB\n", f), "---\nstatus: superseded\n---\nB\n")
        self.assertEqual(notes.apply_rule("Plain rule\n", f), "---\nstatus: superseded\n---\nPlain rule\n")


class KbTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = {**copy.deepcopy(DEFAULTS), "_root": str(self.root)}
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / "src").mkdir()
        (self.root / "src/a.py").write_text('"""A module for the task list."""\n')
        self.kd = self.root / ".knowledge"
        (self.kd / "rules").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, text):
        (self.kd / rel).write_text(text)


class InPacks(KbTest):
    def setUp(self):
        super().setUp()
        self.write("gotchas.md", "# Gotchas\n\n- old plain note (E1)\n"
                   "- replaced note (E2) <!-- status: superseded; superseded_by: gotchas -->\n"
                   "- expired note (E3) <!-- expires: 2000-01-01 -->\n"
                   "- future note (E4) <!-- expires: 2999-01-01 -->\n")
        self.write("conventions.md", "# Conventions\n\n- dead convention <!-- status: superseded -->\n- live convention\n")
        self.write("rules/live.md", "---\nsummary: live rule\n---\nLIVE RULE BODY\n")
        self.write("rules/gone.md", "---\nsummary: gone rule\nstatus: superseded\n---\nGONE RULE BODY\n")
        self.write("rules/old.md", "---\nsummary: old rule\nexpires: 2000-01-01\n---\nOLD RULE BODY\n")
        kb.update(self.cfg, self.root, use_llm=False)
        self.pack = kb.context(self.cfg, self.root, "Change `src/a.py` note")

    def test_superseded_and_expired_notes_are_absent(self):
        for gone in ("replaced note", "expired note", "dead convention", "GONE RULE BODY", "OLD RULE BODY"):
            self.assertNotIn(gone, self.pack)

    def test_old_and_live_notes_stay_without_their_comment(self):
        for kept in ("- old plain note (E1)", "- future note (E4)", "- live convention", "LIVE RULE BODY"):
            self.assertIn(kept, self.pack)
        self.assertNotIn("<!--", self.pack)

    def test_digest_and_review_rules_skip_dead_rules(self):
        digest = (self.kd / "rules-digest.md").read_text()
        self.assertIn("live rule", digest)
        self.assertNotIn("gone rule", digest)
        self.assertNotIn("GONE RULE BODY", kb.review_rules(self.cfg, self.root, ["src/a.py"]))
        self.assertNotIn("dead convention", kb.review_rules(self.cfg, self.root, ["src/a.py"]))



def commit(root, msg, when):
    env = {**os.environ, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", msg], cwd=root, check=True, env=env)


class VerifyInPacks(KbTest):
    def test_changed_ref_is_marked_unchanged_is_not(self):
        (self.root / "src/b.py").write_text('"""Other."""\n')
        commit(self.root, "one", "2026-11-01T12:00:00")
        (self.root / "src/a.py").write_text('"""A module for the task list, changed."""\n')
        commit(self.root, "two", "2026-12-05T12:00:00")
        self.write("gotchas.md", "# Gotchas\n\n- about a <!-- refs: src/a.py; verified: 2026-12-01 -->\n"
                   "- about b <!-- refs: src/b.py; verified: 2026-12-01 -->\n"
                   "- same day <!-- refs: src/a.py; verified: 2026-12-05 -->\n")
        self.write("rules/r.md", "---\nsummary: rule about a\nrefs: src/a.py\nverified: 2026-11-15\n---\nBODY\n")
        kb.update(self.cfg, self.root, use_llm=False)
        pack = kb.context(self.cfg, self.root, "Change `src/a.py`")
        self.assertIn("- about a (verify: src/a.py changed since 2026-12-01)", pack)
        self.assertIn("- about b", pack.splitlines())
        self.assertIn("- same day", pack.splitlines())
        self.assertIn("### rule about a (verify: src/a.py changed since 2026-11-15)", pack)
        self.assertEqual(kb.changed_since(self.root)("src/a.py", "2026-12-05"), False)



class AllNotes(KbTest):
    def test_bullets_and_rules_with_line_numbers(self):
        self.write("gotchas.md", "# Gotchas\n\n- g1\n- g2 <!-- expires: 2000-01-01 -->\n")
        self.write("rules/r.md", "---\nsummary: rule one\nrefs: [src/a.py]\n---\nBODY\n")
        got = [(n["file"], n["line"], n["text"], n["meta"]) for n in kb.all_notes(self.cfg, self.root)]
        self.assertEqual(got, [("gotchas.md", 3, "g1", {}), ("gotchas.md", 4, "g2", {"expires": "2000-01-01"}),
                               ("rules/r.md", None, "rule one", {"refs": ["src/a.py"]})])

    def test_garden_on_a_repo(self):
        self.write("gotchas.md", "# Gotchas\n\n- moved <!-- refs: src/gone.py -->\n- here <!-- refs: src/a.py -->\n")
        found = kb.garden(self.cfg, self.root)
        self.assertEqual([(f["kind"], f["text"]) for f in found], [("orphaned", "moved")])



def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class Apply(KbTest):
    def setUp(self):
        super().setUp()
        git(self.root, "config", "user.email", "t@t")
        git(self.root, "config", "user.name", "t")
        (self.root / ".gitignore").write_text(".agent/runs/\n")
        self.write("gotchas.md", "# Gotchas\n\n- moved <!-- refs: src/gone.py -->\n- keep\n")
        self.write("conventions.md", "# Conventions\n\n- fine\n")
        self.write("rules/old.md", "---\nsummary: old\nexpires: 2000-01-01\n---\nB\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "init")

    def test_one_commit_of_just_the_listed_files(self):

        msg = kb.garden_apply(self.cfg, self.root, kb.garden(self.cfg, self.root))
        self.assertIn("2 notes marked superseded", msg)
        self.assertEqual(git(self.root, "status", "--porcelain"), "?? .knowledge/rules-digest.md\n")  # generated
        self.assertNotIn("old", (self.kd / "rules-digest.md").read_text())
        self.assertEqual(git(self.root, "show", "--name-only", "--format=%s", "HEAD").split(),
                         ["chore(kb):", "garden", "2", "notes", ".knowledge/gotchas.md", ".knowledge/rules/old.md"])
        self.assertIn("- moved <!-- status: superseded; refs: src/gone.py -->\n- keep\n", (self.kd / "gotchas.md").read_text())
        self.assertEqual(kb.garden(self.cfg, self.root), [])
        rows = (self.root / ".agent/runs/lessons.jsonl").read_text()
        self.assertIn('"action": "garden"', rows)

    def test_only_stale_is_nothing_to_apply(self):

        self.assertEqual(kb.garden_apply(self.cfg, self.root, [{**note("x"), "kind": "stale"}]),
                         "kb garden: nothing to apply (stale notes need a human: re-verify and update `verified`)")

    def test_refuses_dirty_target(self):

        (self.kd / "gotchas.md").write_text((self.kd / "gotchas.md").read_text() + "- new\n")
        with self.assertRaisesRegex(ValueError, "uncommitted changes"):
            kb.garden_apply(self.cfg, self.root, kb.garden(self.cfg, self.root))



class Doctor(KbTest):
    def test_counts_by_kind_or_ok(self):
        from types import SimpleNamespace
        from agentkit import doctor
        ctx = SimpleNamespace(cfg=self.cfg)
        self.assertEqual(doctor.check_notes(ctx), [doctor.result("notes", True)])
        self.write("gotchas.md", "# G\n\n- moved <!-- refs: src/gone.py -->\n- old <!-- expires: 2000-01-01 -->\n")
        self.assertEqual(doctor.check_notes(ctx), [doctor.info(
            "notes", "1 expired, 1 orphaned: `agent-kit kb garden` (--apply marks them superseded)")])



class Readers(KbTest):
    """Other readers of gotchas/conventions/rules see live notes only, without the comment (#63 review)."""

    def test_search_path_of_a_big_gotchas_file_filters_and_marks(self):
        (self.root / "src/a.py").write_text('"""A module for the task list."""\n')
        commit(self.root, "one", "2026-12-05T12:00:00")
        filler = "".join(f"- unrelated filler note number {i} about something else entirely here\n" for i in range(50))
        self.write("gotchas.md", "# Gotchas\n\n" + filler + "- zebracorn dead <!-- status: superseded -->\n"
                   "- zebracorn live <!-- refs: src/a.py; verified: 2026-12-01 -->\n")
        kb.update(self.cfg, self.root, use_llm=False)
        pack = kb.context(self.cfg, self.root, "zebracorn")
        self.assertIn("- zebracorn live (verify: src/a.py changed since 2026-12-01)", pack)
        self.assertNotIn("zebracorn dead", pack)

    def test_retro_known_lessons(self):
        from agentkit import retro
        self.write("gotchas.md", "# G\n\n- live one <!-- refs: a.py -->\n- dead one <!-- status: superseded -->\n")
        self.write("rules/gone.md", "---\nsummary: gone rule\nstatus: superseded\n---\nB\n")
        known = retro._known_lessons(self.cfg, self.root)
        self.assertIn("- live one", known)
        self.assertNotIn("dead one", known)
        self.assertNotIn("<!--", known)
        self.assertNotIn("gone rule", known)

    def test_lesson_dedupe_ignores_the_comment(self):
        long = "Always close the store file handle before renaming the backup"
        self.write("gotchas.md", f"# G\n\n- {long} (E1) <!-- refs: src/a.py, src/b.py; verified: 2026-12-01 -->\n")
        self.assertEqual(kb.add_lessons(self.cfg, self.root, [("gotchas", long, "E2")]), 0)
        from agentkit import inbox
        self.assertIn(long, inbox._known(self.cfg, self.root))


if __name__ == "__main__":
    unittest.main()
