"""The Markdown backlog format: parse, check and write BACKLOG.md items (pure).
Run: python3 -m unittest tests.test_backlog"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import backlog  # noqa: E402

TEXT = """# Backlog

Free text before the first item is ignored.

## BL-1: Add a priority field
Status: done
Priority: 2

### Done when
- [x] tasks have a priority

## BL-2: Remove a task
Status: ready
Priority: 1
Where: `todo/app.py`
Blocked by: BL-1, BL-7

Add `remove(id)`.

Check: `python3 -m unittest`

### Done when
- [ ] removes a task
- [ ] tests for a missing id

### Notes

**agent-kit** 2026-12-16T10:00:00Z
> Which id is meant?
> The list index.

## BL-3: Later
Status: todo

### Done when
- [ ] something
"""


class Parse(unittest.TestCase):
    def setUp(self):
        self.items = {i["id"]: i for i in backlog.parse(TEXT)}

    def test_items_in_file_order_with_fields(self):
        self.assertEqual(list(self.items), ["BL-1", "BL-2", "BL-3"])
        b = self.items["BL-2"]
        self.assertEqual((b["number"], b["title"], b["status"], b["priority"], b["where"]),
                         (2, "Remove a task", "ready", 1, "`todo/app.py`"))
        self.assertEqual(b["blocked_by"], ["BL-1", "BL-7"])

    def test_missing_priority_and_where(self):
        b = self.items["BL-3"]
        self.assertEqual((b["priority"], b["where"], b["blocked_by"]), (None, None, []))

    def test_body_is_text_after_fields_without_notes(self):
        body = self.items["BL-2"]["body"]
        self.assertTrue(body.startswith("Add `remove(id)`."), body)
        self.assertIn("Check: `python3 -m unittest`", body)
        self.assertIn("### Done when", body)
        self.assertNotIn("Notes", body)

    def test_notes(self):
        self.assertEqual(self.items["BL-2"]["notes"], [
            {"author": "agent-kit", "at": "2026-12-16T10:00:00Z", "body": "Which id is meant?\nThe list index."}])
        self.assertEqual(self.items["BL-1"]["notes"], [])

    def test_heading_inside_code_fence_is_no_item(self):
        text = TEXT + "\n```\n## BL-9: not an item\n```\n"
        self.assertEqual([i["id"] for i in backlog.parse(text)], ["BL-1", "BL-2", "BL-3"])


class Problems(unittest.TestCase):
    def test_good_file_has_none_but_unknown_blocker(self):
        self.assertEqual(backlog.problems(TEXT), ["BL-2: blocked by unknown item BL-7"])

    def test_each_problem(self):
        text = ("## BL-1: A\nStatus: maybe\nPriority: high\n\n## BL-1: Again\nStatus: ready\n\n### Done when\n- [ ] x\n"
                "## XY-1: Same number\nStatus: ready\n\n### Done when\n- [ ] x\n## BL-4: No status\n\n### Done when\n- x\n")
        self.assertEqual(backlog.problems(text), [
            "BL-1: unknown status 'maybe' (one of: todo, ready, wip, needs_human, refine, done)",
            "BL-1: priority 'high' is not a whole number",
            "BL-1: no 'Done when' section",
            "BL-1: duplicate ID",
            "XY-1: number 1 is also BL-1",
            "BL-4: no Status line"])

    def test_no_items(self):
        self.assertEqual(backlog.problems("# Backlog\n"), ["no items (`## <ID>: <title>` headings, e.g. `## BL-1: ...`)"])


class Writes(unittest.TestCase):
    def test_set_status_changes_only_that_line(self):
        new = backlog.set_status(TEXT, "BL-2", "wip")
        self.assertEqual({i["id"]: i["status"] for i in backlog.parse(new)}, {"BL-1": "done", "BL-2": "wip", "BL-3": "todo"})
        self.assertEqual(new.replace("Status: wip", "Status: ready"), TEXT)

    def test_set_status_adds_a_missing_line(self):
        text = "## BL-4: No status\n\n### Done when\n- x\n"
        self.assertEqual(backlog.set_status(text, "BL-4", "ready"), "## BL-4: No status\nStatus: ready\n\n### Done when\n- x\n")

    def test_unknown_id_raises(self):
        with self.assertRaises(KeyError):
            backlog.set_status(TEXT, "BL-9", "wip")

    def test_set_body_keeps_fields_and_notes(self):
        new = backlog.set_body(TEXT, "BL-2", "New text.\n\n### Done when\n- [ ] one\n")
        b = {i["id"]: i for i in backlog.parse(new)}["BL-2"]
        self.assertEqual(b["body"], "New text.\n\n### Done when\n- [ ] one\n")
        self.assertEqual((b["status"], b["blocked_by"], len(b["notes"])), ("ready", ["BL-1", "BL-7"], 1))
        self.assertEqual(backlog.parse(new)[2]["title"], "Later")

    def test_add_note_creates_the_section_and_quotes_lines(self):
        new = backlog.add_note(TEXT, "BL-3", "agent-kit", "2026-12-16T11:00:00Z", "## Needs a human\nwhy")
        b = backlog.parse(new)[2]
        self.assertEqual(b["notes"], [{"author": "agent-kit", "at": "2026-12-16T11:00:00Z", "body": "## Needs a human\nwhy"}])
        self.assertEqual(len(backlog.parse(new)), 3)  # the quoted heading starts no item
        new2 = backlog.add_note(new, "BL-3", "me", "2026-12-16T12:00:00Z", "ok")
        self.assertEqual([n["author"] for n in backlog.parse(new2)[2]["notes"]], ["agent-kit", "me"])


class LoopBody(unittest.TestCase):
    def test_done_when_becomes_the_criteria_heading_and_back(self):
        body = backlog.parse(TEXT)[1]["body"]
        lb = backlog.loop_body(body, "acceptance criteria")
        self.assertIn("### Acceptance criteria\n- [ ] removes a task", lb)
        self.assertEqual(backlog.stored_body(lb, "acceptance criteria"), body)

    def test_stored_body_demotes_top_headings(self):
        self.assertEqual(backlog.stored_body("## What\nx\n\n## Acceptance criteria\n\n- [ ] a\n", "acceptance criteria"),
                         "### What\nx\n\n### Done when\n\n- [ ] a\n")


if __name__ == "__main__":
    unittest.main()
