"""doctor: setup checks, with external commands replaced by a fake runner."""
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import doctor  # noqa: E402
from agentkit.config import DEFAULTS  # noqa: E402


class FakeRun:
    """Answers commands by their first words; unknown tools raise FileNotFoundError like a missing binary."""

    def __init__(self, answers=None, missing=()):
        self.answers = {"git": (0, ""), "gh": (0, ""), "claude": (0, ""), **(answers or {})}
        self.missing = set(missing)

    def __call__(self, cmd, cwd=None, check=False, **kw):
        if cmd[0] in self.missing:
            raise FileNotFoundError(cmd[0])
        for n in range(len(cmd), 0, -1):
            hit = self.answers.get(" ".join(cmd[:n]))
            if hit is not None:
                code, stdout = hit
                return subprocess.CompletedProcess(cmd, code, stdout, "")
        return subprocess.CompletedProcess(cmd, 0, "", "")


def config(root, user=None):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["_root"] = str(root)
    cfg["_configured"] = user is not None
    if user is not None:
        (root / ".agent").mkdir(parents=True, exist_ok=True)
        (root / ".agent" / "config.json").write_text(json.dumps(user))
    return cfg


LABELS = json.dumps([{"name": n} for n in ("ready-for-agent", "in-progress", "done", "needs-human", "needs-refinement")])
HEALTHY = {"gh label list": (0, LABELS), "git ls-remote": (0, "abc\trefs/heads/main\n")}


class Doctor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        self.home = Path(self.tmp.name) / "home"
        self.root.mkdir()
        self.home.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def results(self, cfg, run, run_gates=None, environ=None):
        return {r["name"]: r for r in doctor.check(cfg, run=run, run_gates=run_gates, environ=environ or {},
                                                   user_settings=self.home / ".claude" / "settings.json")}

    def test_missing_tool_fails_with_hint(self):
        res = self.results(config(self.root, {}), FakeRun(HEALTHY, missing={"claude"}))
        self.assertFalse(res["claude"]["ok"])
        self.assertIn("install", res["claude"]["hint"].lower())
        self.assertTrue(res["git"]["ok"])

    def md(self):
        c = config(self.root, {})
        c["tracker"]["type"] = "markdown"
        return c

    def test_backlog_is_checked_only_for_markdown(self):
        self.assertNotIn("backlog", self.results(config(self.root, {}), FakeRun(HEALTHY)))

    def test_backlog_ok_counts_statuses(self):
        text = "## BL-1: A\nStatus: ready\n\n### Done when\n- a\n\n## BL-2: B\nStatus: done\n\n### Done when\n- b\n"
        res = self.results(self.md(), FakeRun({**HEALTHY, "git show": (0, text)}))["backlog"]
        self.assertTrue(res["ok"])
        self.assertIn("BACKLOG.md on origin/main: 2 items (1 ready, 1 done)", res["hint"])

    def test_backlog_warns_on_local_work_that_is_not_in_the_file(self):
        text = "## BL-1: A\nStatus: needs_human\n\n### Done when\n- a\n"
        ov = self.root / ".agent" / "runs" / "backlog-status.json"
        ov.parent.mkdir(parents=True, exist_ok=True)
        ov.write_text(json.dumps({"items": {"BL-1": {"status": "done", "notes": [{"author": "agent-kit", "at": "t", "body": "x"}]}},
                                  "added": {"BL-1": "## BL-1: Other\nStatus: todo\n\n### Done when\n- b\n"}}))
        res = self.results(self.md(), FakeRun({**HEALTHY, "git show": (0, text)}))["backlog"]
        self.assertTrue(res["warn"])
        for part in ("done here but not in the file: BL-1 (set Status: done and push)",
                     "split items clash with pushed ones: BL-1 (give them a free number)", "1 note only local"):
            self.assertIn(part, res["hint"])

    def test_backlog_problems_fail(self):
        res = self.results(self.md(), FakeRun({**HEALTHY, "git show": (0, "## BL-1: A\nStatus: maybe\n")}))["backlog"]
        self.assertFalse(res["ok"])
        self.assertIn("unknown status 'maybe'", res["hint"])

    def test_backlog_missing_fails(self):
        res = self.results(self.md(), FakeRun({**HEALTHY, "git show": (128, "")}))["backlog"]
        self.assertFalse(res["ok"])
        self.assertIn("commit and push it", res["hint"])

    def test_labels_and_protection_skip_markdown_tickets_but_not_prs(self):
        names = self.results(self.md(), FakeRun({**HEALTHY, "git show": (128, "")}))
        self.assertNotIn("labels", names)

    RULES = "gh api --paginate --slurp repos/{owner}/{repo}/rules/branches/main"
    CLASSIC = "gh api repos/{owner}/{repo}/branches/main/protection"
    NOT_FOUND = json.dumps({"message": "Branch not protected", "status": "404"})

    def test_branch_protection_reports_required_checks(self):
        rules = json.dumps([[{"type": "required_status_checks",
                              "parameters": {"required_status_checks": [{"context": "test"}]}}]])
        res = self.results(config(self.root, {}), FakeRun({**HEALTHY, self.RULES: (0, rules),
                                                           self.CLASSIC: (1, self.NOT_FOUND)}))
        self.assertTrue(res["branch protection"]["ok"])
        self.assertFalse(res["branch protection"]["warn"])
        self.assertIn("test", res["branch protection"]["hint"])

    def test_unprotected_base_warns_only_with_auto_merge(self):
        run = FakeRun({**HEALTHY, self.RULES: (0, "[]"), self.CLASSIC: (1, self.NOT_FOUND)})
        self.assertFalse(self.results(config(self.root, {}), run)["branch protection"]["warn"])
        cfg = config(self.root, {})
        cfg["merge"]["policy"] = "auto"
        r = self.results(cfg, run)["branch protection"]
        self.assertTrue(r["ok"] and r["warn"])
        self.assertIn("allow_unprotected", r["hint"])

    def test_unreadable_protection_warns(self):
        denied = json.dumps({"message": "Must have admin rights to Repository.", "status": "403"})
        run = FakeRun({**HEALTHY, self.RULES: (0, "[]"), self.CLASSIC: (1, denied)})
        r = self.results(config(self.root, {}), run)["branch protection"]
        self.assertTrue(r["ok"] and r["warn"])
        self.assertIn("admin rights", r["hint"])

    def test_gh_not_logged_in(self):
        res = self.results(config(self.root, {}), FakeRun({**HEALTHY, "gh auth status": (1, "")}))
        self.assertFalse(res["gh auth"]["ok"])
        self.assertIn("gh auth login", res["gh auth"]["hint"])

    def test_claude_logged_in(self):
        out = json.dumps({"loggedIn": True, "authMethod": "claude.ai"})
        res = self.results(config(self.root, {}), FakeRun({**HEALTHY, "claude auth status": (0, out)}))
        self.assertTrue(res["claude auth"]["ok"])
        self.assertFalse(res["claude auth"]["warn"])

    def test_claude_not_logged_in(self):
        for answer in ((0, json.dumps({"loggedIn": False})), (1, "")):
            res = self.results(config(self.root, {}), FakeRun({**HEALTHY, "claude auth status": answer}))
            self.assertFalse(res["claude auth"]["ok"], answer)
            self.assertIn("claude auth login", res["claude auth"]["hint"])

    def test_claude_api_key_counts_as_auth(self):
        out = json.dumps({"loggedIn": False, "authMethod": "none"})  # what `claude auth status` says with only a key
        res = self.results(config(self.root, {}), FakeRun({**HEALTHY, "claude auth status": (0, out)}),
                           environ={"ANTHROPIC_API_KEY": "sk-x"})
        self.assertTrue(res["claude auth"]["ok"])
        self.assertIn("ANTHROPIC_API_KEY", res["claude auth"]["hint"])
        self.assertNotIn("sk-x", res["claude auth"]["hint"])

    def test_claude_auth_unreadable_warns(self):
        res = self.results(config(self.root, {}), FakeRun({**HEALTHY, "claude auth status": (0, "not json")}))
        self.assertTrue(res["claude auth"]["ok"] and res["claude auth"]["warn"])

    def test_claude_missing_fails_auth_too(self):
        res = self.results(config(self.root, {}), FakeRun(HEALTHY, missing=("claude",)))
        self.assertFalse(res["claude auth"]["ok"])

    def test_missing_config(self):
        res = self.results(config(self.root), FakeRun(HEALTHY))
        self.assertFalse(res["config"]["ok"])
        self.assertIn("agent-kit init", res["config"]["hint"])

    def test_old_guard_keys_warn_to_rename(self):
        cfg = config(self.root, {"gates": [], "guard": {"deny_bash": ["x"]}})
        cfg["guard"]["_old_keys"] = ["deny_bash"]
        res = self.results(cfg, FakeRun(HEALTHY))
        self.assertIn("guard.deny_bash: rename to guard.extra_deny_bash", res["config"]["hint"])

    def test_unsafe_allow_bash_warns_with_each_entry(self):
        cfg = config(self.root, {})
        cfg["implement"]["allow_bash"] = ["pytest *", "make *", "npx *"]
        res = self.results(cfg, FakeRun(HEALTHY))["allow_bash"]
        self.assertTrue(res["warn"])
        self.assertIn("make *", res["hint"])
        self.assertIn("npx *", res["hint"])
        self.assertNotIn("pytest", res["hint"])
        self.assertIn("refuse", res["hint"])

    def test_unsafe_allow_bash_opted_in_still_warns(self):
        cfg = config(self.root, {})
        cfg["implement"].update(allow_bash=["make *"], allow_unsafe_bash=True)
        res = self.results(cfg, FakeRun(HEALTHY))["allow_bash"]
        self.assertTrue(res["warn"])
        self.assertNotIn("refuse", res["hint"])

    def test_unsafe_gate_command_warns(self):
        cfg = config(self.root, {})
        cfg["gates"] = [{"name": "any", "cmd": "bash"}]
        self.assertIn("bash *", self.results(cfg, FakeRun(HEALTHY))["allow_bash"]["hint"])

    def test_narrow_allow_bash_passes(self):
        cfg = config(self.root, {})
        cfg["implement"]["allow_bash"] = ["pytest *"]
        res = self.results(cfg, FakeRun(HEALTHY))["allow_bash"]
        self.assertTrue(res["ok"])
        self.assertFalse(res["warn"])

    def test_unknown_config_keys_warn_but_free_maps_allowed(self):
        user = {"loop": {"max_fix_round": 3}, "modles": {}, "workspace": {"env": {"ANY_NAME": "1"}}}
        res = self.results(config(self.root, user), FakeRun(HEALTHY))
        self.assertTrue(res["config"]["ok"])
        self.assertTrue(res["config"]["warn"])
        self.assertIn("loop.max_fix_round", res["config"]["hint"])
        self.assertIn("modles", res["config"]["hint"])
        self.assertNotIn("ANY_NAME", res["config"]["hint"])

    def test_valid_config(self):
        res = self.results(config(self.root, {"gates": ["make test"], "loop": {"max_fix_rounds": 1}}), FakeRun(HEALTHY))
        self.assertTrue(res["config"]["ok"])

    def test_missing_labels_named(self):
        only_ready = json.dumps([{"name": "ready-for-agent"}])
        res = self.results(config(self.root, {}), FakeRun({**HEALTHY, "gh label list": (0, only_ready)}))
        self.assertFalse(res["labels"]["ok"])
        self.assertIn("in-progress", res["labels"]["hint"])
        self.assertIn("done", res["labels"]["hint"])
        self.assertNotIn("ready-for-agent", res["labels"]["hint"])

    def test_base_branch_missing_on_remote(self):
        res = self.results(config(self.root, {}), FakeRun({**HEALTHY, "git ls-remote": (0, "")}))
        self.assertFalse(res["base branch"]["ok"])
        self.assertIn("origin/main", res["base branch"]["hint"])

    def test_healthy_setup_passes_remote_checks(self):
        res = self.results(config(self.root, {}), FakeRun(HEALTHY))
        self.assertTrue(res["labels"]["ok"])
        self.assertTrue(res["base branch"]["ok"])

    def test_gates_none_configured(self):
        res = self.results(config(self.root, {}), FakeRun(HEALTHY), run_gates=lambda: {"ok": True, "results": []})
        self.assertFalse(res["gates"]["ok"])
        self.assertIn("gates", res["gates"]["hint"])

    def test_failing_gate_named(self):
        report = {"ok": False, "results": [{"name": "lint", "ok": True}, {"name": "test", "ok": False}]}
        cfg = config(self.root, {})
        cfg["gates"] = ["make lint", "make test"]
        res = self.results(cfg, FakeRun(HEALTHY), run_gates=lambda: report)
        self.assertFalse(res["gates"]["ok"])
        self.assertIn("test", res["gates"]["hint"])
        self.assertNotIn("lint", res["gates"]["hint"])

    def test_no_gates_still_checks_they_are_configured(self):
        cfg = config(self.root, {})
        self.assertFalse(self.results(cfg, FakeRun(HEALTHY), run_gates=None)["gates"]["ok"])
        cfg["gates"] = ["make test"]
        self.assertTrue(self.results(cfg, FakeRun(HEALTHY), run_gates=None)["gates"]["ok"])

    def test_knowledge_base(self):
        cfg = config(self.root, {})
        self.assertFalse(self.results(cfg, FakeRun(HEALTHY))["knowledge base"]["ok"])
        (self.root / ".knowledge").mkdir()
        (self.root / ".knowledge" / "files.jsonl").write_text("")
        self.assertTrue(self.results(cfg, FakeRun(HEALTHY))["knowledge base"]["ok"])

    def settings(self, base, data):
        (base / ".claude").mkdir(parents=True, exist_ok=True)
        (base / ".claude" / "settings.json").write_text(json.dumps(data))

    def committed(self, settings):
        """FakeRun answers with settings as origin/<base>'s .claude/settings.json."""
        return FakeRun({**HEALTHY, "git show": (0, json.dumps(settings))})

    def test_hooks_missing_fails_like_run_would_refuse(self):
        res = self.results(config(self.root, {}), FakeRun(HEALTHY))
        self.assertFalse(res["hooks"]["ok"])
        self.assertIn("agent-kit hooks install", res["hooks"]["hint"])
        self.assertIn("guard.required", res["hooks"]["hint"])

    def test_hooks_missing_only_warns_when_the_guard_is_not_required(self):
        cfg = config(self.root, {})
        cfg["guard"]["required"] = False
        res = self.results(cfg, FakeRun(HEALTHY))["hooks"]
        self.assertEqual((res["ok"], res["warn"]), (True, True))

    def test_hooks_only_in_the_working_copy_fail(self):
        from agentkit import hooks
        self.settings(self.root, hooks.merge({}))
        self.assertFalse(self.results(config(self.root, {}), FakeRun(HEALTHY))["hooks"]["ok"])

    def test_hooks_on_origin_or_in_user_settings(self):
        from agentkit import hooks
        self.settings(self.root, hooks.merge({}))
        self.assertFalse(self.results(config(self.root, {}), self.committed(hooks.merge({})))["hooks"]["warn"])
        (self.root / ".claude" / "settings.json").unlink()
        self.settings(self.home, hooks.merge({}))
        self.assertFalse(self.results(config(self.root, {}), FakeRun(HEALTHY))["hooks"]["warn"])

    def test_hooks_checked_also_when_stop_gate_off(self):
        cfg = config(self.root, {})
        cfg["hooks"]["stop_gate"] = False
        self.assertFalse(self.results(cfg, FakeRun(HEALTHY))["hooks"]["ok"])

    def test_old_install_names_the_missing_events(self):
        self.settings(self.root, {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "agent-kit hook stop"}]}]}})
        cfg = config(self.root, {})
        cfg["guard"]["required"] = False
        hint = self.results(cfg, FakeRun(HEALTHY))["hooks"]["hint"]
        self.assertIn("PreToolUse", hint)
        self.assertIn("SessionStart", hint)

    def test_install_without_the_repeat_hook_names_it(self):
        from agentkit import hooks
        s = hooks.merge({})
        del s["hooks"]["PostToolUseFailure"]
        self.settings(self.root, s)
        res = self.results(config(self.root, {}), self.committed(s))["hooks"]
        self.assertTrue(res["warn"])
        self.assertIn("PostToolUseFailure", res["hint"])

    def test_recent_guard_denials_warn(self):
        import time
        log = self.root / ".agent" / "runs" / "hooks.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text(json.dumps({"ts": int(time.time()), "event": "guard", "outcome": "block", "cwd": "/wt/5",
                                   "note": "agent-kit guard: blocked Bash: curl"}) + "\n")
        res = self.results(config(self.root, {}), FakeRun(HEALTHY))["guard denials"]
        self.assertTrue(res["warn"])
        self.assertIn("blocked Bash", res["hint"])

    def failing_run(self, n, ts):
        d = self.root / ".agent" / "runs" / str(n)
        d.mkdir(parents=True)
        (d / "state.json").write_text(json.dumps({"number": n, "gate_failures": [{"ts": ts, "round": 0, "results": [
            {"name": "test", "ok": False, "secs": 1, "output": "E   assert 2 == 1"}]}]}))
        (d / "cost.jsonl").write_text(json.dumps({"ts": ts, "step": "implement", "usd": 0.05}) + "\n")

    def retro_row(self, ts, mode):
        with (self.root / ".agent" / "runs" / "retro.jsonl").open("a") as f:
            f.write(json.dumps({"ts": ts, "mode": mode}) + "\n")

    def test_retro_ok_without_repeats(self):
        self.failing_run(1, 100)
        res = self.results(config(self.root, {}), FakeRun(HEALTHY))["retro"]
        self.assertEqual((res["ok"], res["warn"]), (True, False))

    def test_repeats_since_the_last_retro_warn(self):
        self.failing_run(1, 100)
        self.failing_run(2, 300)
        self.retro_row(200, "llm")
        self.retro_row(250, "no-llm")  # --no-llm, refused and failed retros learn nothing: they do not count
        self.assertFalse(self.results(config(self.root, {}), FakeRun(HEALTHY))["retro"]["warn"])
        self.failing_run(3, 400)
        res = self.results(config(self.root, {}), FakeRun(HEALTHY))["retro"]
        self.assertTrue(res["warn"])
        self.assertEqual(res["hint"], "in 2 runs since the last retro: 1 repeated gate errors, 0 review findings, "
                                      "0 denied tools: run `agent-kit retro`")

    def test_a_later_address_call_on_old_runs_does_not_warn_again(self):
        self.failing_run(1, 100)
        self.failing_run(2, 150)
        self.retro_row(200, "llm")
        for n in (1, 2):
            with (self.root / ".agent" / "runs" / str(n) / "cost.jsonl").open("a") as f:
                f.write(json.dumps({"ts": 300, "step": "address", "usd": 0.01}) + "\n")
        self.assertFalse(self.results(config(self.root, {}), FakeRun(HEALTHY))["retro"]["warn"])

    def test_recent_hook_errors_warn(self):
        import time
        log = self.root / ".agent" / "runs" / "hooks.jsonl"
        log.parent.mkdir(parents=True)
        now = int(time.time())
        rows = [{"ts": now - 90000, "event": "stop", "outcome": "error", "note": "old one"},
                {"ts": now - 60, "event": "stop", "outcome": "pass"},
                {"ts": now - 30, "event": "post-edit", "outcome": "error", "note": "TimeoutExpired: ruff",
                 "cwd": "/wt/7-add"}]
        log.write_text("".join(json.dumps(r) + "\n" for r in rows))
        res = self.results(config(self.root, {}), FakeRun(HEALTHY))["hook errors"]
        self.assertTrue(res["warn"])
        self.assertIn("1 in the last 24h", res["hint"])
        self.assertIn("TimeoutExpired: ruff", res["hint"])
        self.assertIn("/wt/7-add", res["hint"])
        self.assertNotIn("old one", res["hint"])

    def test_repeated_failures_warn(self):
        import time
        log = self.root / ".agent" / "runs" / "hooks.jsonl"
        log.parent.mkdir(parents=True)
        now = int(time.time())
        rows = [{"ts": now - 90000, "event": "repeat", "outcome": "block", "count": 9, "tool": "Bash"},
                {"ts": now - 60, "event": "repeat", "outcome": "pass", "count": 1, "tool": "Bash"},
                {"ts": now - 30, "event": "repeat", "outcome": "block", "count": 4, "tool": "Bash", "cwd": "/wt/7-add",
                 "note": "same Bash call failed 4 times: told to diagnose"}]
        log.write_text("".join(json.dumps(r) + "\n" for r in rows))
        res = self.results(config(self.root, {}), FakeRun(HEALTHY))["repeated failures"]
        self.assertTrue(res["warn"])
        self.assertIn("1 in the last 24h", res["hint"])
        self.assertIn("/wt/7-add", res["hint"])
        self.assertIn("failed 4 times", res["hint"])

    def test_repeated_failures_ok_or_off(self):
        res = self.results(config(self.root, {}), FakeRun(HEALTHY))["repeated failures"]
        self.assertEqual((res["ok"], res["warn"]), (True, False))
        cfg = config(self.root, {})
        cfg["hooks"]["repeat_limit"] = 0
        self.assertIn("repeat_limit is 0", self.results(cfg, FakeRun(HEALTHY))["repeated failures"]["hint"])

    def test_hook_error_window_from_config(self):
        import time
        log = self.root / ".agent" / "runs" / "hooks.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text(json.dumps({"ts": int(time.time()) - 7200, "event": "stop", "outcome": "error", "note": "x"}) + "\n")
        cfg = config(self.root, {})
        cfg["hooks"]["error_window_hours"] = 1
        self.assertFalse(self.results(cfg, FakeRun(HEALTHY))["hook errors"]["warn"])

    def test_no_hook_errors(self):
        res = self.results(config(self.root, {}), FakeRun(HEALTHY))["hook errors"]
        self.assertFalse(res["warn"])
        self.assertTrue(res["ok"])

    def test_render_and_ok(self):
        rs = [doctor.result("git", True), doctor.warning("config", "unknown keys (typo?): x"),
              doctor.result("gh auth", False, "run `gh auth login`")]
        self.assertEqual(doctor.render(rs), "OK   git\nWARN config -> unknown keys (typo?): x\n"
                                            "FAIL gh auth -> run `gh auth login`")
        self.assertFalse(doctor.all_ok(rs))
        self.assertTrue(doctor.all_ok(rs[:2]))



class LoopModes(unittest.TestCase):
    """doctor: loop.refine is a known mode; loop.parallel fits merge.max_open_prs and the workspace mode."""

    def check(self, **loop):
        cfg = copy.deepcopy(DEFAULTS)
        cfg["loop"].update(loop.pop("loop", {}))
        for k, v in loop.items():
            cfg[k].update(v)
        return {r["name"]: r for r in doctor.check_loop_modes(SimpleNamespace(cfg=cfg))}

    def test_defaults_ok(self):
        res = self.check()
        self.assertTrue(res["refine"]["ok"] and not res["refine"]["warn"])
        self.assertTrue(res["parallel"]["ok"] and not res["parallel"]["warn"])

    def test_unknown_refine_mode_fails(self):
        self.assertEqual(self.check(loop={"refine": "on"})["refine"],
                         {"name": "refine", "ok": False, "warn": False, "hint": "loop.refine must be off, check or auto (got 'on')"})

    def test_parallel_above_max_open_prs_warns(self):
        r = self.check(loop={"parallel": 3}, merge={"max_open_prs": 2})["parallel"]
        self.assertTrue(r["warn"])
        self.assertIn("at most 2 run at once", r["hint"])

    def test_parallel_in_branch_mode_fails(self):
        r = self.check(loop={"parallel": 2}, merge={"max_open_prs": 2}, workspace={"mode": "branch"})["parallel"]
        self.assertFalse(r["ok"])
        self.assertIn("workspace.mode", r["hint"])

    def test_parallel_not_a_positive_int_fails(self):
        self.assertFalse(self.check(loop={"parallel": 0})["parallel"]["ok"])

    def test_questions(self):
        self.assertTrue(self.check()["questions"]["ok"])
        self.assertTrue(self.check(loop={"questions": {"enabled": True, "max_rounds": 1}})["questions"]["ok"])
        self.assertFalse(self.check(loop={"questions": {"enabled": "yes", "max_rounds": 1}})["questions"]["ok"])
        self.assertFalse(self.check(loop={"questions": {"enabled": True, "max_rounds": 0}})["questions"]["ok"])
        self.assertTrue(self.check(loop={"questions": {"enabled": True, "max_rounds": 1, "default_after_hours": 24}})["questions"]["ok"])
        self.assertFalse(self.check(loop={"questions": {"enabled": True, "max_rounds": 1, "default_after_hours": 0}})["questions"]["ok"])
        self.assertFalse(self.check(loop={"questions": {"enabled": True, "max_rounds": 1, "default_after_hours": "1d"}})["questions"]["ok"])

    def test_plan_first(self):
        self.assertTrue(self.check()["plan_first"]["ok"])
        self.assertTrue(self.check(loop={"plan_first": []})["plan_first"]["ok"])
        self.assertTrue(self.check(loop={"plan_first": ["M", "L"]})["plan_first"]["ok"])
        r = self.check(loop={"plan_first": ["XL"]})["plan_first"]
        self.assertFalse(r["ok"])
        self.assertIn("XL", r["hint"])
        self.assertFalse(self.check(loop={"plan_first": "L"})["plan_first"]["ok"])
        self.assertFalse(self.check(loop={"size": {"M": {"criteria": 3}}})["plan_first"]["ok"])
        self.assertFalse(self.check(loop={"size": {"M": {"criteria": -1}, "L": {}}})["plan_first"]["ok"])
        self.assertFalse(self.check(loop={"size": {"M": {"lines": 3}, "L": {}}})["plan_first"]["ok"])

    def test_merge_policy(self):
        self.assertTrue(self.check()["merge"]["ok"] and not self.check()["merge"]["warn"])
        self.assertTrue(self.check(merge={"policy": "auto"})["merge"]["ok"])
        self.assertFalse(self.check(merge={"policy": "always"})["merge"]["ok"])
        self.assertFalse(self.check(merge={"method": "fast-forward"})["merge"]["ok"])
        self.assertTrue(self.check(merge={"policy": "auto", "require_checks": False})["merge"]["warn"])

    def test_scope(self):
        self.assertTrue(self.check()["scope"]["ok"])
        self.assertTrue(self.check(loop={"scope": "E18-01..E18-04"})["scope"]["ok"])
        r = self.check(loop={"scope": "E18-04..E18-01"})["scope"]
        self.assertFalse(r["ok"])
        self.assertIn("loop.scope: bad range", r["hint"])
        self.assertFalse(self.check(loop={"scope": 5})["scope"]["ok"])


if __name__ == "__main__":
    unittest.main()
