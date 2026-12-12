"""#51: the generated index (files.jsonl, tree.md, rules-digest.md) stays out of ticket PRs; a kit worktree at
origin/<base> holds the fresh local index; `kb publish` ships it in one refresh PR."""
import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import config as kconfig, kb, kbhome, util  # noqa: E402
from agentkit.loop import Loop, Run  # noqa: E402
from test_failure_states import Repo  # noqa: E402  the bare-origin repo and fake tracker of #46


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


GENERATED = [".knowledge/files.jsonl", ".knowledge/rules-digest.md", ".knowledge/tree.md"]


class Generated(unittest.TestCase):
    def test_paths_follow_kb_dir(self):
        from test_failure_states import config
        self.assertEqual(kb.generated(config()), GENERATED)
        self.assertEqual(kb.generated(config(kb={"dir": "docs/kb/"})),
                         ["docs/kb/files.jsonl", "docs/kb/rules-digest.md", "docs/kb/tree.md"])


class KbRepo(Repo):
    """Repo of #46 with a committed knowledge base on origin/main."""

    def setUp(self):
        super().setUp()
        self.addCleanup(self.doCleanups)
        with redirect_stderr(io.StringIO()):
            kb.update(self.cfg, self.repo, use_llm=False)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "kb")
        git(self.repo, "push", "-q", "origin", "main")
        self.change = True

    def ship(self, lp=None):
        lp = lp or self.loop()
        lp.tr.find_pr = lambda b: None
        lp.tr.create_pr = lambda *a, **k: "https://github.com/o/r/pull/9"
        run, issue = Run(self.cfg, 7), {**self.tr.issue, "key": "#7"}
        with redirect_stderr(io.StringIO()) as err:
            ws = lp.workspace(run, issue)
            (ws / "new_mod.py").write_text("def added():\n    return 1\n")
            lp._ship(run, ws, issue, {"summary": "s", "lessons": ["Ids are ints"]}, None)
        self.log = err.getvalue()
        return ws, Run(self.cfg, 7)


class Ship(KbRepo):
    def test_ticket_branch_has_note_and_lessons_but_no_generated_index(self):
        ws, _ = self.ship()
        changed = git(ws, "diff", "--name-only", "origin/main...HEAD").splitlines()
        self.assertIn(".knowledge/tickets/_7.md", changed)
        self.assertIn(".knowledge/inbox/_7-1.md", changed)
        self.assertIn("new_mod.py", changed)
        self.assertEqual([p for p in changed if p in GENERATED], [])

    def test_stale_generated_copy_in_the_worktree_is_left_uncommitted(self):
        (self.repo / ".knowledge" / "tree.md").write_text("# Code map\n\nfresher local copy\n")
        lp = self.loop()
        run, issue = Run(self.cfg, 7), {**self.tr.issue, "key": "#7"}
        with redirect_stderr(io.StringIO()):
            ws = lp.workspace(run, issue)
        (ws / ".knowledge" / "tree.md").write_text("# Code map\n\nfresher local copy\n")
        self.assertFalse(lp._has_changes(ws))
        (ws / "app.py").write_text("x = 5\n")
        self.assertTrue(lp._has_changes(ws))
        lp._commit(ws, "wip")
        self.assertEqual(git(ws, "show", "--name-only", "--format=", "HEAD"), "app.py")

    def test_branch_mode_never_copies_into_the_main_checkout(self):
        self.cfg["workspace"]["mode"] = "branch"
        with redirect_stderr(io.StringIO()):
            kbhome.ensure(self.cfg, self.repo)
        (kbhome.home(self.cfg) / ".knowledge" / "tree.md").write_text("# Code map\n\nfrom the home\n")
        with redirect_stderr(io.StringIO()):
            ws = self.loop().workspace(Run(self.cfg, 7), {**self.tr.issue, "key": "#7"})
        self.assertEqual(ws, self.repo)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_generated_copy_is_no_protected_finding(self):
        self.cfg["guard"]["protected"] = [".knowledge/**"]
        lp = self.loop()
        run, issue = Run(self.cfg, 7), {**self.tr.issue, "key": "#7"}
        with redirect_stderr(io.StringIO()):
            ws = lp.workspace(run, issue)
        (ws / ".knowledge" / "tree.md").write_text("# Code map\n\nfresher\n")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(lp._protected_findings(run, ws, issue), [])


def merge_on_origin(test, files):
    """Another clone pushes `files` to origin/main, like a merged ticket PR."""
    other = Path(test.tmp.name) / "other"
    if not other.exists():
        git(test.tmp.name, "clone", "-q", str(Path(test.tmp.name) / "origin.git"), "other")
        git(other, "config", "user.email", "t@t")
        git(other, "config", "user.name", "t")
    git(other, "pull", "-q", "origin", "main")
    for name, text in files.items():
        (other / name).write_text(text)
    git(other, "add", "-A")
    git(other, "commit", "-q", "-m", "merged")
    git(other, "push", "-q", "origin", "main")


def rows(d):
    return kb._load_rows(Path(d) / ".knowledge")


class Home(KbRepo):
    def refresh(self):
        with redirect_stderr(io.StringIO()) as err:
            res = kbhome.refresh(self.cfg, self.repo, use_llm=False)
        self.log = err.getvalue()
        return res

    def test_home_sits_beside_the_ticket_worktrees(self):
        self.assertEqual(kbhome.home(self.cfg), Path(self.tmp.name).resolve() / "wt" / kbhome.HOME)

    def test_ensure_makes_a_detached_worktree_at_origin_base(self):
        with redirect_stderr(io.StringIO()):
            h = kbhome.ensure(self.cfg, self.repo)
        self.assertEqual(git(h, "rev-parse", "HEAD"), git(self.repo, "rev-parse", "origin/main"))
        self.assertEqual(git(h, "branch", "--show-current"), "")
        self.assertIn("app.py", rows(h))

    def test_ensure_seeds_an_untracked_index_from_the_main_checkout(self):
        git(self.repo, "rm", "-q", "--cached", *GENERATED)
        git(self.repo, "commit", "-q", "-m", "untrack index")
        git(self.repo, "push", "-q", "origin", "main")
        row = {**rows(self.repo)["app.py"], "summary": "Holds x.", "src": "llm"}
        (self.repo / ".knowledge" / "files.jsonl").write_text(json.dumps(row) + "\n")
        with redirect_stderr(io.StringIO()):
            h = kbhome.ensure(self.cfg, self.repo)
        self.assertEqual(rows(h)["app.py"]["summary"], "Holds x.")

    def test_refresh_indexes_merged_files_and_keeps_local_summaries(self):
        with redirect_stderr(io.StringIO()):
            h = kbhome.ensure(self.cfg, self.repo)
        local = rows(h)
        local["app.py"].update(summary="Holds x.", src="llm")
        (h / ".knowledge" / "files.jsonl").write_text("".join(json.dumps(r) + "\n" for r in local.values()))
        merge_on_origin(self, {"merged_mod.py": "def merged():\n    return 2\n"})
        res = self.refresh()
        self.assertEqual(git(h, "rev-parse", "HEAD"), git(self.repo, "rev-parse", "origin/main"))
        got = rows(h)
        self.assertIn("merged_mod.py", got)
        self.assertEqual(got["app.py"]["summary"], "Holds x.")
        self.assertEqual((res["files"], res["changed"]), (2, 1))
        self.assertEqual(res["head"], git(self.repo, "rev-parse", "--short", "origin/main"))
        self.assertIn("merged", (h / ".knowledge" / "tree.md").read_text())


class LoopUsesHome(KbRepo):
    def test_context_pack_finds_merged_files_without_touching_the_main_checkout(self):
        lp = self.loop()
        with redirect_stderr(io.StringIO()):
            kbhome.ensure(self.cfg, self.repo)
            merge_on_origin(self, {"merged_mod.py": "def merged_helper():\n    return 2\n"})
            kbhome.refresh(self.cfg, self.repo, use_llm=False)
            pack = lp._context({"title": "Use merged_helper", "body": "Call merged_helper.", "blocked_by": []}, "#7")
        self.assertIn("merged_mod.py", pack)
        self.assertNotIn("merged_mod.py", rows(self.repo))

    def test_first_context_creates_the_home_from_the_main_checkout(self):
        with redirect_stderr(io.StringIO()):
            self.loop()._context({"title": "app", "body": "x", "blocked_by": []}, "#7")
        self.assertIn("app.py", rows(kbhome.home(self.cfg)))

    def test_new_worktree_gets_the_fresh_generated_files_uncommitted(self):
        with redirect_stderr(io.StringIO()):
            kbhome.ensure(self.cfg, self.repo)
            merge_on_origin(self, {"merged_mod.py": "def merged_helper():\n    return 2\n"})
            kbhome.refresh(self.cfg, self.repo, use_llm=False)
            (kbhome.home(self.cfg) / ".knowledge" / "tree.md").write_text("# Code map\n\nfrom the home\n")
            lp = self.loop()
            ws = lp.workspace(Run(self.cfg, 7), {**self.tr.issue, "key": "#7"})
        self.assertEqual((ws / ".knowledge" / "tree.md").read_text(), "# Code map\n\nfrom the home\n")
        self.assertIn("merged_mod.py", rows(ws))
        self.assertFalse(lp._has_changes(ws))


class NoKb(Repo):
    def test_no_index_anywhere_means_no_pack_and_no_home(self):
        with redirect_stderr(io.StringIO()):
            pack = self.loop()._context({"title": "t", "body": "b", "blocked_by": []}, "#7")
        self.assertEqual(pack, "(no knowledge base yet)")
        self.assertFalse(kbhome.home(self.cfg).exists())


class Reconcile(KbRepo):
    """A merge seen by reconcile refreshes the index home once per pass, summaries charged to the merged ticket."""

    def setUp(self):
        super().setUp()
        self.summarized = []
        with redirect_stderr(io.StringIO()):
            kbhome.ensure(self.cfg, self.repo)

    def claude(self, text, *, cwd, step, cost_log=None, **kw):
        if step == "summarize":
            self.summarized.append((Path(cwd), Path(cost_log)))
            paths = [l[4:] for l in text.splitlines() if l.startswith("### ")]
            return {"items": [{"path": p, "summary": f"About {p}."} for p in paths]}, "sid"
        return super().claude(text, cwd=cwd, step=step, cost_log=cost_log, **kw)

    def open_run(self, n, url):
        run = Run(self.cfg, n)
        run.set(key=f"#{n}", number=n, status="pr_open", pr=url, branch=f"b{n}")
        self.tr.prs[url] = {"state": "MERGED", "url": url}
        return run

    def reconcile(self):
        with redirect_stderr(io.StringIO()) as err:
            self.loop().reconcile()
        self.log = err.getvalue()
        return util.read_jsonl(kconfig.runs_dir(self.cfg) / kconfig.KB_LOG)

    def test_merge_refreshes_the_home_once_with_summaries_for_new_files(self):
        self.open_run(7, "u7")
        self.open_run(8, "u8")
        merge_on_origin(self, {"merged_mod.py": "def merged_helper():\n    return 2\n"})
        got = self.reconcile()
        self.assertEqual(len(got), 1)
        row = got[0]
        self.assertEqual((row["action"], row["merged"], row["files"], row["changed"], row["llm"]),
                         ("refresh", [7, 8], 2, 1, 2))  # app.py was seeded without a summary: filled too
        self.assertEqual(row["head"], git(self.repo, "rev-parse", "--short", "origin/main"))
        self.assertEqual(rows(kbhome.home(self.cfg))["merged_mod.py"]["summary"], "About merged_mod.py.")
        self.assertEqual(self.summarized, [(kbhome.home(self.cfg), Path(Run(self.cfg, 8).cost_log))])  # the last merged run
        for n in (7, 8):
            self.assertEqual(Run(self.cfg, n)["status"], "done")
            self.assertTrue(Run(self.cfg, n)["merged"])
        self.assertIn("kb: index refreshed at", self.log)

    def test_no_merge_no_refresh(self):
        run = self.open_run(7, "u7")
        self.tr.prs["u7"]["state"] = "OPEN"
        self.assertEqual(self.reconcile(), [])
        self.assertEqual(Run(self.cfg, 7)["status"], "pr_open")
        self.assertIsNone(run["merged"])

    def test_a_failed_refresh_is_a_row_and_the_merge_still_counts(self):
        self.open_run(7, "u7")
        git(self.repo, "remote", "set-url", "origin", str(Path(self.tmp.name) / "gone.git"))
        got = self.reconcile()
        self.assertEqual(Run(self.cfg, 7)["status"], "done")
        self.assertEqual((got[0]["action"], got[0]["merged"]), ("refresh", [7]))
        self.assertIn("command failed", got[0]["error"])
        self.assertIn("kb: index refresh failed", self.log)

    def test_a_failed_refresh_is_retried_by_the_next_reconcile_without_a_merge(self):
        self.open_run(7, "u7")
        good = git(self.repo, "remote", "get-url", "origin")
        git(self.repo, "remote", "set-url", "origin", str(Path(self.tmp.name) / "gone.git"))
        self.reconcile()
        git(self.repo, "remote", "set-url", "origin", good)
        merge_on_origin(self, {"merged_mod.py": "def merged_helper():\n    return 2\n"})
        got = self.reconcile()
        self.assertEqual(len(got), 2)
        self.assertEqual((got[1]["merged"], got[1].get("retry"), got[1].get("error")), ([], True, None))
        self.assertIn("merged_mod.py", rows(kbhome.home(self.cfg)))
        self.assertEqual(self.summarized[-1][1], Path(Run(self.cfg, 7).cost_log))
        self.assertEqual(len(self.reconcile()), 2)  # worked: no more retries


class PublishBase(KbRepo):
    """A fake tracker for the refresh PR and an index home."""

    def setUp(self):
        super().setUp()
        self.pr, self.created, self.edited = None, [], []
        self.tr.find_pr = lambda branch: self.pr
        self.tr.create_pr = lambda base, head, title, bf, draft=False: self.created.append(
            (base, head, title, Path(bf).read_text())) or "https://github.com/o/r/pull/30"
        self.tr.edit_pr_body = lambda ref, bf: self.edited.append((ref, Path(bf).read_text()))
        with redirect_stderr(io.StringIO()):
            kbhome.ensure(self.cfg, self.repo)

    def publish(self):
        with redirect_stderr(io.StringIO()) as err:
            row = self.loop().publish_index()
        self.log = err.getvalue()
        return row

    def merged(self, name):
        merge_on_origin(self, {name: "def f():\n    return 2\n"})
        with redirect_stderr(io.StringIO()):
            kbhome.refresh(self.cfg, self.repo, use_llm=False)

    def branch_files(self):
        git(self.repo, "fetch", "-q", "origin")
        return git(self.repo, "diff", "--name-only", "origin/main", "origin/agent-kit/kb-refresh").splitlines()



class Publish(PublishBase):
    """`kb publish`: one fixed branch from origin/<base> plus the generated files; one PR, opened or updated."""

    def test_opens_one_pr_with_only_the_generated_files(self):
        self.merged("merged_mod.py")
        row = self.publish()
        self.assertEqual(self.branch_files(), [".knowledge/files.jsonl", ".knowledge/tree.md"])
        self.assertEqual(len(self.created), 1)
        base, head, title, body = self.created[0]
        self.assertEqual((base, head, title), ("main", "agent-kit/kb-refresh", "chore(kb): refresh index"))
        self.assertIn("agent-kit kb publish", body)
        self.assertEqual((row["action"], row["result"], row["pr"]), ("publish", "opened", "https://github.com/o/r/pull/30"))
        self.assertEqual(row["files"], [".knowledge/files.jsonl", ".knowledge/tree.md"])
        logged = util.read_jsonl(kconfig.runs_dir(self.cfg) / kconfig.KB_LOG)
        self.assertEqual(logged[-1], row)

    def test_an_open_pr_is_updated_and_the_branch_rebuilt(self):
        self.merged("merged_mod.py")
        self.publish()
        self.pr = {"number": 30, "state": "OPEN", "url": "https://github.com/o/r/pull/30"}
        self.merged("second_mod.py")
        row = self.publish()
        self.assertEqual((row["result"], len(self.created), [e[0] for e in self.edited]), ("updated", 1, [30]))
        self.assertEqual(git(self.repo, "rev-parse", "origin/agent-kit/kb-refresh~1"), git(self.repo, "rev-parse", "origin/main"))
        self.assertIn("second_mod.py", git(self.repo, "show", "origin/agent-kit/kb-refresh:.knowledge/files.jsonl"))

    def test_closed_pr_gets_a_new_one_and_a_log_line(self):
        self.merged("merged_mod.py")
        self.pr = {"number": 29, "state": "CLOSED", "url": "https://github.com/o/r/pull/29"}
        row = self.publish()
        self.assertEqual((row["result"], len(self.created)), ("opened", 1))
        self.assertIn("pull/29 was closed without merge", self.log)

    def test_nothing_new_against_base_opens_nothing(self):
        row = self.publish()
        self.assertEqual((row["result"], self.created, self.edited), ("unchanged", [], []))
        self.assertIn("kb publish: the index on main is current", self.log)

    def test_a_foreign_push_to_the_branch_is_not_overwritten(self):
        self.merged("merged_mod.py")
        self.publish()
        other = Path(self.tmp.name) / "other"
        git(other, "fetch", "-q", "origin")
        git(other, "checkout", "-q", "-b", "fix", "origin/agent-kit/kb-refresh")
        (other / "fix.txt").write_text("by hand\n")
        git(other, "add", "-A")
        git(other, "commit", "-q", "-m", "by hand")
        git(other, "push", "-q", "origin", "fix:agent-kit/kb-refresh")
        self.merged("second_mod.py")
        row = self.publish()
        self.assertIn("commits kb publish did not push", row["error"])
        git(self.repo, "fetch", "-q", "origin")
        self.assertIn("fix.txt", git(self.repo, "ls-tree", "--name-only", "origin/agent-kit/kb-refresh"))

    def test_republish_after_its_pr_merged_and_branch_deleted(self):
        self.merged("merged_mod.py")
        self.publish()
        git(self.repo, "push", "-q", "origin", "--delete", "agent-kit/kb-refresh")
        self.merged("second_mod.py")
        self.assertEqual(self.publish()["result"], "opened")

    def test_head_is_what_the_home_indexed_and_a_newer_base_is_noted(self):
        self.merged("merged_mod.py")
        indexed = git(kbhome.home(self.cfg), "rev-parse", "--short", "HEAD")
        merge_on_origin(self, {"unseen.py": "x = 1\n"})
        row = self.publish()
        self.assertEqual(row["head"], indexed)
        self.assertEqual(row["base"], git(self.repo, "rev-parse", "--short", "origin/main"))
        self.assertIn("`agent-kit reconcile` refreshes it", self.log)
        self.assertIn(f"`{indexed}`", self.created[0][3])

    def test_unchanged_with_an_open_pr_says_it_is_redundant(self):
        self.pr = {"number": 30, "state": "OPEN", "url": "https://github.com/o/r/pull/30"}
        self.assertEqual(self.publish()["result"], "unchanged")
        self.assertIn("pull/30 is now redundant", self.log)

    def test_custom_branch_name(self):
        self.cfg["kb"]["publish_branch"] = "kb/index"
        self.merged("merged_mod.py")
        self.publish()
        self.assertEqual(self.created[0][1], "kb/index")


class PublishEvery(PublishBase):
    def merge_run(self, n):
        Run(self.cfg, n).set(key=f"#{n}", number=n, status="pr_open", pr=f"u{n}", branch=f"b{n}")
        self.tr.prs[f"u{n}"] = {"state": "MERGED", "url": f"u{n}"}
        merge_on_origin(self, {f"mod_{n}.py": "def f():\n    return 2\n"})
        with redirect_stderr(io.StringIO()) as err:
            self.loop().reconcile()
        self.log = err.getvalue()
        return [r["action"] for r in util.read_jsonl(kconfig.runs_dir(self.cfg) / kconfig.KB_LOG)]

    def test_publishes_after_n_merges_since_the_last_publish(self):
        self.cfg["kb"].update(publish_every=2, llm_summaries=False)
        self.assertEqual(self.merge_run(7), ["refresh"])
        self.assertEqual(self.merge_run(8), ["refresh", "refresh", "publish"])
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.merge_run(9), ["refresh", "refresh", "publish", "refresh"])

    def test_off_by_default(self):
        self.cfg["kb"]["llm_summaries"] = False
        self.merge_run(7)
        self.assertEqual(self.merge_run(8), ["refresh", "refresh"])


class Overview(unittest.TestCase):
    def setUp(self):
        import tempfile
        from test_failure_states import config
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.cfg = config(_root=str(root), workspace={"dir": str(root / "wt")}, kb={"publish_every": 2})
        self.runs = kconfig.runs_dir(self.cfg)

    def state(self, n, **kv):
        util.write_json(self.runs / str(n) / "state.json", {"number": n, **kv})

    def row(self, **kv):
        util.append_jsonl(self.runs / kconfig.KB_LOG, kv)

    def test_counts_merges_after_the_last_good_publish(self):
        self.state(1, status="done", merged=100)
        self.state(2, status="done", merged=300)
        self.state(3, status="done", merged=400)
        self.state(4, status="pr_open")
        self.row(ts=150, action="refresh", head="aaa")
        self.row(ts=200, action="publish", result="opened", pr="https://x/pull/5")
        self.row(ts=350, action="publish", error="boom")
        self.row(ts=410, action="refresh", head="bbb", error="fetch failed")
        o = kbhome.overview(self.cfg)
        self.assertEqual((o["unpublished"], o["pr"], o["home"]), (2, "https://x/pull/5", False))
        self.assertEqual((o["last_refresh"]["ts"], o["last_publish"]["ts"]), (410, 200))

    def test_nothing_yet(self):
        o = kbhome.overview(self.cfg)
        self.assertEqual((o["unpublished"], o["pr"], o["last_refresh"], o["last_publish"]), (0, None, None, None))

    def test_report_line(self):
        from agentkit import report
        self.assertEqual(report.kb_line(self.cfg, now=1000), "")
        self.state(2, status="done", merged=300)
        self.row(ts=400, action="refresh", head="bbb")
        self.row(ts=200, action="publish", result="updated", pr="https://x/pull/5")
        self.assertEqual(report.kb_line(self.cfg, now=400 + 3 * 3600),
                         "kb index: refreshed 3h ago at bbb; 1 merged ticket not published "
                         "(publish_every 2; last PR https://x/pull/5): `agent-kit kb publish`")
        self.row(ts=500, action="refresh", error="fetch failed")
        self.assertIn("last refresh FAILED: fetch failed", report.kb_line(self.cfg, now=600))

    def doctor(self):
        from agentkit import doctor
        return doctor.check_kb_index(doctor.Ctx(self.cfg, None, None, None, now=1000))[0]

    def test_doctor(self):
        r = self.doctor()
        self.assertTrue(r["ok"])
        self.state(2, status="done", merged=300)
        self.row(ts=400, action="refresh", head="bbb")
        r = self.doctor()
        self.assertTrue(r["ok"])
        self.assertIn("1 merged ticket not published", r["hint"])
        self.state(3, status="done", merged=310)
        r = self.doctor()
        self.assertEqual((r["ok"], r.get("warn")), (True, True))
        self.assertIn("2 merged tickets not published (publish_every 2)", r["hint"])
        self.row(ts=500, action="refresh", error="fetch failed")
        r = self.doctor()
        self.assertTrue(r.get("warn"))
        self.assertIn("last index refresh failed: fetch failed", r["hint"])


if __name__ == "__main__":
    unittest.main()
