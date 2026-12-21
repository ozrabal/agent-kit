"""Stream mode of agentkit/llm.py, driven by a fake `claude` script (no LLM calls)."""
import json
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import llm  # noqa: E402

TOOL = {"type": "assistant", "message": {"content": [
    {"type": "tool_use", "name": "Read", "input": {"file_path": "/ws/todo/store.py"}},
    {"type": "tool_use", "name": "StructuredOutput", "input": {"x": 1}}]}}
DENIED = {"type": "user", "message": {"content": [
    {"type": "tool_result", "is_error": True, "content": "Claude requested permissions to use Bash, but you haven't granted it yet."}]}}
REFUSED = {"type": "system", "subtype": "permission_denied", "tool_name": "Bash",
           "message": "A nested command in this command can't be checked before it runs"}
TEXT = {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}}
RESULT = {"type": "result", "is_error": False, "num_turns": 3, "total_cost_usd": 0.0123,
          "structured_output": {"ok": True}, "session_id": "s1", "permission_denials": [{"tool_name": "Bash"}]}


def fake(events, sleep=0):
    lines = "".join(json.dumps(e) + "\n" for e in events)
    return [sys.executable, "-c",
            f"import sys,time; sys.stdin.read(); time.sleep({sleep}); sys.stdout.write({lines!r})"]


class Describe(unittest.TestCase):
    def test_tool_calls_relative_and_errors(self):
        self.assertEqual(llm.describe(TOOL, "/ws"), ["Read todo/store.py"])
        self.assertEqual(len(llm.describe(DENIED)), 1)
        self.assertTrue(llm.describe(DENIED)[0].startswith("  ! Claude requested permissions"))
        self.assertEqual(llm.describe(RESULT), [])

    def test_permission_denied_event_is_one_line(self):
        self.assertEqual(llm.describe(REFUSED),
                         ["  ! denied Bash: A nested command in this command can't be checked before it runs"])

    def test_unexpected_shapes_are_skipped(self):
        for ev in ({"type": "assistant", "message": "text"}, {"type": "user", "message": {"content": ["x"]}}, []):
            self.assertEqual(llm.describe(ev), [])

    def test_render_log_with_denial(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "implement.log"
            p.write_text("\n".join(json.dumps(e) for e in (TOOL, REFUSED, RESULT)) + "\n")
            lines = llm.render_log(p, cwd="/ws")
        self.assertIn("  ! denied Bash: A nested command in this command can't be checked before it runs", lines)
        self.assertEqual(lines[-1], "= done: turns=3 $0.0123 denied=1")

    def test_render_log(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "implement.log"
            p.write_text("\n".join(json.dumps(e) for e in (TOOL, DENIED, TEXT, RESULT)) + "\nnot json\n")
            lines = llm.render_log(p, cwd="/ws")
        self.assertEqual(lines[0], "Read todo/store.py")
        self.assertIn("  > Done.", lines)
        self.assertEqual(lines[-1], "= done: turns=3 $0.0123 denied=1")


class Stream(unittest.TestCase):
    def test_returns_result_and_writes_log(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "runs" / "implement.log"
            res = llm._stream(fake([TOOL, RESULT]), "prompt", cwd=d, step="implement", timeout=30, path=log, runner=llm.LocalRunner())
            self.assertEqual(res["structured_output"], {"ok": True})
            self.assertEqual(len(log.read_text().splitlines()), 2)

    def test_denial_does_not_stop_the_stream(self):
        with tempfile.TemporaryDirectory() as d:
            res = llm._stream(fake([TOOL, REFUSED, RESULT]), "p", cwd=d, step="x", timeout=30, path=Path(d) / "x.log", runner=llm.LocalRunner())
            self.assertEqual(res["session_id"], "s1")

    def test_no_result_is_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(llm.LLMError):
                llm._stream(fake([TOOL]), "p", cwd=d, step="x", timeout=30, path=Path(d) / "x.log", runner=llm.LocalRunner())

    def test_timeout(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(llm.LLMError, "timed out"):
                llm._stream(fake([RESULT], sleep=5), "p", cwd=d, step="x", timeout=0.5, path=Path(d) / "x.log", runner=llm.LocalRunner())


class FakeRunner:
    """Records each run and answers with canned stdout lines (fed to stream when given)."""

    def __init__(self, lines, returncode=0, timed_out=False):
        self.lines, self.returncode, self.timed_out, self.calls = lines, returncode, timed_out, []

    def run(self, cmd, stdin, cwd, env, timeout, stream=None):
        self.calls.append({"cmd": cmd, "stdin": stdin, "cwd": cwd, "env": env, "timeout": timeout,
                           "stream": stream is not None})
        out = "".join(line + "\n" for line in self.lines)
        if stream:
            for line in out.splitlines(keepends=True):
                stream(line)
        return llm.Result(self.returncode, out, "", self.timed_out)


class Runner(unittest.TestCase):
    def test_fake_runner_gets_the_full_command_env_and_cwd(self):
        r = FakeRunner([json.dumps({**RESULT, "usage": {"input_tokens": 10, "cache_creation_input_tokens": 2,
                                                         "cache_read_input_tokens": 5, "output_tokens": 7}})])
        with tempfile.TemporaryDirectory() as d:
            cost = Path(d) / "cost.jsonl"
            res, sid = llm.claude("the prompt", cwd=d, step="review", model="m", schema={"type": "object"},
                                  lean=True, env={"PATH": "/x"}, timeout=7, cost_log=cost, runner=r)
            row = json.loads(cost.read_text())
        call = r.calls[0]
        self.assertEqual(call["cmd"], llm.command(model="m", schema={"type": "object"}, lean=True))
        self.assertEqual((call["stdin"], call["cwd"], call["env"], call["timeout"], call["stream"]),
                         ("the prompt", d, {"PATH": "/x"}, 7, False))
        self.assertEqual((res, sid), ({"ok": True}, "s1"))
        self.assertEqual(sorted(row), sorted(["ts", "step", "model", "secs", "usd", "turns", "in", "cache_w",
                                              "cache_r", "out", "error", "denied"]))
        row.pop("ts"), row.pop("secs")
        self.assertEqual(row, {"step": "review", "model": "m", "usd": 0.0123, "turns": 3, "in": 10, "cache_w": 2,
                               "cache_r": 5, "out": 7, "error": False, "denied": 1})

    def test_stream_mode_through_a_fake_runner_logs_events_and_counts_denials(self):
        r = FakeRunner([json.dumps(TOOL), "not json", json.dumps(RESULT)])
        with tempfile.TemporaryDirectory() as d:
            log, cost = Path(d) / "s.log", Path(d) / "cost.jsonl"
            res, _ = llm.claude("p", cwd=d, step="implement", schema={"type": "object"}, stream_log=log,
                                cost_log=cost, runner=r, env={})
            self.assertEqual(len(log.read_text().splitlines()), 3)
            self.assertEqual(json.loads(cost.read_text())["denied"], 1)
        self.assertTrue(r.calls[0]["stream"])
        self.assertIn("stream-json", r.calls[0]["cmd"])
        self.assertEqual(res, {"ok": True})

    def test_a_timed_out_run_is_an_llm_error(self):
        with tempfile.TemporaryDirectory() as d, self.assertRaisesRegex(llm.LLMError, "timed out after 5s"):
            llm.claude("p", cwd=d, step="x", timeout=5, env={}, runner=FakeRunner([], timed_out=True))

    def test_runner_type_local_is_the_default(self):
        from agentkit import config
        self.assertEqual(config.DEFAULTS["runner"]["type"], "local")
        self.assertIsInstance(llm.runner_for(config.DEFAULTS), llm.LocalRunner)

    def test_an_unknown_runner_type_is_a_config_error(self):
        from agentkit import config
        with self.assertRaisesRegex(config.ConfigError, "runner.type 'ssh'"):
            llm.runner_for({"runner": {"type": "ssh"}})

    def test_bound_passes_the_configured_runner(self):
        from agentkit import config
        fake = FakeRunner([json.dumps(RESULT)])
        with mock.patch.dict(llm.RUNNERS, {"fake": lambda cfg: fake}), tempfile.TemporaryDirectory() as d:
            llm.bound({"runner": {"type": "fake"}})("p", cwd=d, step="x", schema={"type": "object"}, env={})
        self.assertEqual(len(fake.calls), 1)
