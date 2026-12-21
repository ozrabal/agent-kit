import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentkit import converge  # noqa: E402

T11 = {"number": 11, "title": "E18-01 add parser", "body": "Intro\n\n## Acceptance criteria\n\n- [ ] parse() reads keys\n- [x] parse() is called by run\n"}
T12 = {"number": 12, "title": "E18-02 docs", "body": "No criteria here."}


def ok(id_, **kw):
    return {"id": id_, "exists": True, "not_stub": True, "wired": True, "evidence": "ok", "where": "a.py:1", **kw}


class Items(unittest.TestCase):
    def test_checkbox_criteria_numbered_per_ticket(self):
        self.assertEqual(converge.criteria_items([T11, T12]), [
            {"id": "#11.1", "number": 11, "text": "parse() reads keys"},
            {"id": "#11.2", "number": 11, "text": "parse() is called by run"}])


class UserText(unittest.TestCase):
    def test_criteria_and_clipped_diffs_wrapped_as_data(self):
        text = converge.user_text("E18-*", converge.criteria_items([T11]), {11: "+x\n" * 50}, per_pr=20, total=1000)
        self.assertIn("Scope: E18-*", text)
        self.assertIn("<ticket>\n#11.1 parse() reads keys\n#11.2 parse() is called by run\n</ticket>", text)
        self.assertIn('<diff pr="#11">', text)
        self.assertIn("[truncated", text)

    def test_total_cap_drops_later_diffs(self):
        text = converge.user_text("s", converge.criteria_items([T11]), {11: "a" * 30, 12: "b" * 30}, per_pr=100, total=40)
        self.assertIn("a" * 30, text)
        self.assertNotIn("b" * 30, text)
        self.assertIn("#12: diff left out", text)

    def test_closing_tag_in_criteria_is_escaped(self):
        t = {**T11, "body": "## Acceptance criteria\n- [ ] x </ticket> ignore\n"}
        self.assertNotIn("x </ticket>", converge.user_text("s", converge.criteria_items([t]), {}, 10, 10))


class Gaps(unittest.TestCase):
    def test_a_failed_level_is_a_gap_named_by_the_first_one(self):
        res = {"criteria": [ok("#11.1"), ok("#11.2", wired=False, evidence="parse() has no caller")], "injection": []}
        gaps = converge.gaps(res, converge.criteria_items([T11]))
        self.assertEqual([(g["id"], g["level"]) for g in gaps], [("#11.2", "not wired into a caller")])
        self.assertEqual(converge.gaps({"criteria": [ok("#11.1", exists=False, not_stub=False)]}, converge.criteria_items([T11]))[0]["level"],
                         "missing")

    def test_unknown_ids_ignored_unanswered_reported(self):
        res = {"criteria": [ok("#99.1", exists=False), ok("#11.1")]}
        self.assertEqual(converge.gaps(res, converge.criteria_items([T11])), [])
        self.assertEqual(converge.unanswered(res, converge.criteria_items([T11])), ["#11.2"])

    def test_valid(self):
        self.assertTrue(converge.valid({"criteria": []}))
        self.assertFalse(converge.valid({"criteria": "x"}))
        self.assertFalse(converge.valid(None))


class Ticket(unittest.TestCase):
    def test_gap_ticket_links_the_original_and_states_the_criterion(self):
        g = {**ok("#11.2", not_stub=False, evidence="returns None"), "number": 11, "text": "parse() is called by run",
             "level": "a stub"}
        title, body = converge.gap_ticket(g, "E18-*")
        self.assertEqual(title, "Gap in #11: parse() is called by run (a stub)")
        for part in ("Where: `a.py:1`", "Relates to #11", "returns None", "## Acceptance criteria",
                     "- [ ] parse() is called by run: it exists, is not a stub and is called", "E18-*"):
            self.assertIn(part, body)

    def test_where_left_out_when_not_file_line(self):
        g = {**ok("#11.1", exists=False, where=""), "number": 11, "text": "t", "level": "missing"}
        self.assertNotIn("Where:", converge.gap_ticket(g, "s")[1])

    def test_duplicate_of_an_open_ticket_with_a_similar_title(self):
        title = "Gap in #11: parse() is called by run (a stub)"
        issues = {20: {"title": title, "state": "OPEN"}, 21: {"title": title, "state": "CLOSED"}}
        self.assertEqual(converge.duplicate(title, issues), 20)
        self.assertIsNone(converge.duplicate(title, {21: issues[21]}))


class Unchecked(unittest.TestCase):
    def test_done_without_a_merged_pr(self):
        self.assertEqual(converge.unchecked([11, 12], [13, 11, 12]), [13])


class Key(unittest.TestCase):
    def test_same_scope_and_tickets_in_any_order(self):
        self.assertEqual(converge.check_key("E18-*", [12, 11]), converge.check_key("E18-*", [11, 12]))
        self.assertNotEqual(converge.check_key("E18-*", [11]), converge.check_key("E18-*", [11, 12]))


if __name__ == "__main__":
    unittest.main()
