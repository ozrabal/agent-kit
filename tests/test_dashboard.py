"""dashboard: `agent-kit report --html`, one self-contained page from the run files."""
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import dashboard, report, summary  # noqa: E402

EVIL = '<script>alert("x")</script>'


def row(ticket=7, **kw):
    r = {"ticket": ticket, "key": f"#{ticket}", "title": "Add remove", "status": "pr_open", "usd": 1.25,
         "calls": 3, "fix_rounds": 1, "review_rounds": 1, "gates": "ok", "tdd": "-"}
    r.update(kw)
    return r


def data(rows=(), summary=None, **kw):
    rows = list(rows)
    d = {"report": {"rows": rows, "total": {"usd": round(sum(r["usd"] for r in rows), 4),
                                            "calls": sum(r["calls"] for r in rows)}, "perspectives": {}},
         "summary": summary or {"done": [], "not_done": [], "needs_you": []}, "states": {}, "calls": [],
         "hooks": [], "retro": []}
    d.update(kw)
    return d


class Page(unittest.TestCase):
    def test_a_ticket_title_is_escaped_everywhere(self):
        summary = {"done": [], "not_done": [], "needs_you": [
            {"number": 7, "key": "#7", "bucket": "needs_you", "text": f"#7 {EVIL}", "action": EVIL, "link": None}]}
        html = dashboard.page(data([row(title=EVIL, status=EVIL)], summary))
        self.assertNotIn("<script", html)
        self.assertIn("&lt;script&gt;", html)

    def test_the_page_loads_nothing_from_outside(self):
        html = dashboard.page(data([row()]))
        self.assertTrue(html.startswith("<!DOCTYPE html>"))
        self.assertIsNone(re.search(r"<script|<link|src=|@import|url\(", html))

    def test_the_ticket_table_shows_status_rounds_cost_and_links(self):
        states = {7: {"pr": "https://github.com/o/r/pull/9", "url": "https://github.com/o/r/issues/7"}}
        html = dashboard.page(data([row()], states=states))
        for text in ("#7", "Add remove", "pr_open", "$1.2500", 'href="https://github.com/o/r/pull/9"',
                     'href="https://github.com/o/r/issues/7"'):
            self.assertIn(text, html)

    def test_only_http_links_become_hrefs(self):
        html = dashboard.page(data([row()], states={7: {"pr": "javascript:alert(1)"}}))
        self.assertNotIn('href="javascript', html)

    def test_the_summary_block_lists_each_bucket(self):
        summary = {"done": [{"number": 7, "key": "#7", "bucket": "done", "text": "#7 PR #9 (merged)",
                             "action": None, "link": None}],
                   "not_done": [], "needs_you": [{"number": 8, "key": "#8", "bucket": "needs_you",
                                                   "text": "#8 review comments", "action": "answer", "link": None}]}
        html = dashboard.page(data([row(), row(8)], summary))
        self.assertIn("Done", html)
        self.assertIn("#7 PR #9 (merged)", html)
        self.assertIn("Needs you", html)
        self.assertIn("#8 review comments", html)

    def test_cost_per_step_sums_rounds_of_the_same_step(self):
        calls = [{"ticket": 7, "ts": 100, "step": "implement", "usd": 1.0},
                 {"ticket": 7, "ts": 200, "step": "fix-gates:1", "usd": 0.25},
                 {"ticket": 7, "ts": 300, "step": "fix-gates:2", "usd": 0.5},
                 {"ticket": 7, "ts": 400, "step": EVIL, "usd": 0.1}]
        html = dashboard.page(data([row(usd=1.85)], calls=calls))
        section = html.split("<h2>Cost per step</h2>", 1)[1]
        self.assertIn("<td>fix-gates</td><td class=n>$0.7500</td>", section)
        self.assertIn("<td>implement</td><td class=n>$1.0000</td>", section)
        self.assertNotIn("<script", html)

    def test_cost_over_time_groups_calls_by_utc_day(self):
        day = 86400
        calls = [{"ticket": 7, "ts": 20 * 365 * day, "step": "implement", "usd": 1.0},
                 {"ticket": 7, "ts": 20 * 365 * day + 60, "step": "review", "usd": 0.5},
                 {"ticket": 8, "ts": 20 * 365 * day + day, "step": "implement", "usd": 0.25}]
        html = dashboard.page(data([row(usd=1.5), row(8, usd=0.25)], calls=calls))
        section = html.split("<h2>Cost over time</h2>", 1)[1]
        self.assertIn("<td>1989-12-27</td><td class=n>$1.5000</td><td class=n>2</td>", section)
        self.assertIn("<td>1989-12-28</td><td class=n>$0.2500</td><td class=n>1</td>", section)

    def test_hook_blocks_are_counted_per_event_and_listed(self):
        hooks = [{"ts": 100, "event": "guard", "outcome": "block", "tool": "Bash", "command": EVIL, "note": EVIL},
                 {"ts": 110, "event": "guard", "outcome": "block", "tool": "Bash", "command": "rm -rf /"},
                 {"ts": 120, "event": "stop", "outcome": "give_up", "blocks": 3},
                 {"ts": 130, "event": "post-edit", "outcome": "pass"}]
        html = dashboard.page(data(hooks=hooks))
        section = html.split("<h2>Hook blocks and denials</h2>", 1)[1].split("<h2>", 1)[0]
        self.assertIn("<td>guard</td><td>block</td><td class=n>2</td>", section)
        self.assertIn("<td>stop</td><td>give_up</td><td class=n>1</td>", section)
        self.assertNotIn("pass", section)
        self.assertIn("rm -rf /", section)
        self.assertNotIn("<script", html)

    def test_retro_runs_are_listed(self):
        retro = [{"ts": 100, "mode": "dry-run", "usd": 0.05, "rules": ["a", "b"], "gotchas": 1, "config": 0}]
        html = dashboard.page(data(retro=retro))
        section = html.split("<h2>Retro</h2>", 1)[1]
        self.assertIn("<td>dry-run</td><td class=n>$0.0500</td><td class=n>2</td><td class=n>1</td>", section)

    def test_permission_denials_are_counted_per_ticket_and_step(self):
        calls = [{"ticket": 7, "key": "E1-07", "ts": 100, "step": "implement", "usd": 1.0, "denied": 2},
                 {"ticket": 7, "key": "E1-07", "ts": 200, "step": "fix-gates:1", "usd": 0.1, "denied": 0},
                 {"ticket": 7, "key": "E1-07", "ts": 300, "step": "implement", "usd": 0.1, "denied": 1}]
        html = dashboard.page(data([row(key="E1-07")], calls=calls))
        section = html.split("<h2>Hook blocks and denials</h2>", 1)[1].split("<h2>", 1)[0]
        self.assertIn("<td>E1-07</td><td>implement</td><td class=n>3</td>", section)
        self.assertNotIn("fix-gates", section)

    def test_sub_cent_costs_keep_four_decimals_like_report_json(self):
        html = dashboard.page(data([row(usd=0.0042)]))
        self.assertIn("$0.0042", html)

    def test_cost_per_step_names_the_ticket_by_its_key(self):
        calls = [{"ticket": 7, "key": "E1-07", "ts": 100, "step": "implement", "usd": 1.0}]
        html = dashboard.page(data([row(key="E1-07")], calls=calls))
        self.assertIn("<td>E1-07</td><td>implement</td>", html.split("<h2>Cost per step</h2>", 1)[1])

    def test_a_summary_entry_links_to_what_asks_for_you(self):
        summary = {"done": [], "not_done": [], "needs_you": [
            {"number": 8, "key": "#8", "bucket": "needs_you", "text": "#8 questions", "action": "answer",
             "link": "https://github.com/o/r/issues/8#issuecomment-1"}]}
        html = dashboard.page(data(summary=summary))
        self.assertIn('<a href="https://github.com/o/r/issues/8#issuecomment-1">answer</a>', html)

    def test_no_runs_still_renders_a_page(self):
        html = dashboard.page(data())
        self.assertIn("no runs", html)


class Collect(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runs = Path(self.tmp.name)

    def run_dir(self, n, state, calls):
        d = self.runs / str(n)
        d.mkdir()
        (d / "state.json").write_text(json.dumps(state))
        (d / "cost.jsonl").write_text("".join(json.dumps(c) + "\n" for c in calls))

    def test_the_page_numbers_match_report_json(self):
        self.run_dir(7, {"key": "#7", "title": EVIL, "status": "done", "touched": 300,
                         "sessions": [{"id": "s7", "step": "implement"}],
                         "pr": "https://github.com/o/r/pull/9"},
                     [{"ts": 300, "step": "implement", "usd": 1.234}, {"ts": 400, "step": "review", "usd": 0.5}])
        self.run_dir(8, {"key": "#8", "title": "B", "status": "pr_open", "touched": 50},
                     [{"ts": 50, "step": "implement", "usd": 9.0}])
        (self.runs / "hooks.jsonl").write_text(json.dumps({"ts": 50, "event": "guard", "outcome": "block"}) + "\n"
                                               + json.dumps({"ts": 350, "event": "stop", "outcome": "block",
                                                             "session": "s7"}) + "\n"
                                               + json.dumps({"ts": 360, "event": "guard", "outcome": "block",
                                                             "session": "other"}) + "\n")
        d = dashboard.collect(self.runs, since=100)
        rep = report.collect(self.runs, since=100)
        self.assertEqual(d["report"], rep)
        self.assertEqual(d["summary"], summary.build([s for s in report.states(self.runs)
                                                      if summary.touched_since(s, 100)]))
        self.assertEqual([(c["key"], c["step"]) for c in d["calls"]], [("#7", "implement"), ("#7", "review")])
        self.assertEqual([h["event"] for h in d["hooks"]], ["stop"])
        html = dashboard.page(d)
        self.assertIn(f"${rep['total']['usd']:.4f}", html)
        self.assertNotIn("#8", html.split("<h2>Tickets</h2>", 1)[1])
        self.assertNotIn("<script", html)

    def test_write_creates_the_folder_and_returns_the_path(self):
        out = self.runs / "deep" / "r.html"
        self.assertEqual(dashboard.write(self.runs, out), out)
        self.assertTrue(out.read_text().startswith("<!DOCTYPE html>"))


if __name__ == "__main__":
    unittest.main()
