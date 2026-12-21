"""The only place that calls an LLM: headless `claude -p` with JSON output.

lean=True replaces the system prompt and drops MCP servers, which cuts a
trivial call from ~50k to ~1k input tokens. Use it for summarize and review.
Every call is appended to a cost log.

stream_log=<path> streams the session instead (stream-json): every event is
written to that file and each tool call is printed as it happens. Same tokens,
same result; only the output format differs.
"""
import abc
import functools
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import NamedTuple

from . import container
from .agentenv import agent_env
from .config import ConfigError
from .util import append_jsonl, log, read_jsonl


class LLMError(RuntimeError):
    pass


class Result(NamedTuple):
    """What a runner returns: exit code, output (stream mode: stdout and stderr merged in stdout), timeout flag."""
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


class Runner(abc.ABC):
    """Where a claude session runs. run() never raises on a timeout: it returns timed_out=True.
    stream: None = capture the output; a callable = called with every output line as it arrives."""

    @abc.abstractmethod
    def run(self, cmd, stdin, cwd, env, timeout, stream=None):
        """-> Result."""


class LocalRunner(Runner):
    """A subprocess on this machine."""

    def run(self, cmd, stdin, cwd, env, timeout, stream=None):
        if stream is None:
            try:
                r = subprocess.run(cmd, cwd=cwd, input=stdin, text=True, capture_output=True, timeout=timeout,
                                   env=env)
            except subprocess.TimeoutExpired:
                return Result(-1, "", "", True)
            return Result(r.returncode, r.stdout, r.stderr)
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        fired = threading.Event()

        def kill():
            fired.set()
            proc.kill()

        timer = threading.Timer(timeout, kill)
        timer.start()
        out = []
        try:
            proc.stdin.write(stdin)
            proc.stdin.close()
            for line in proc.stdout:
                out.append(line)
                stream(line)
            proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
        return Result(proc.returncode, "".join(out), "", fired.is_set())


class ContainerRunner(Runner):
    """claude in a docker/podman container (agentkit/container.py: mounts, forwarded names). A call with
    `--tools ""` runs here (it can touch nothing, and the host keychain login works); so does any call made from
    inside a container. A timeout kills the container too."""

    def __init__(self, cfg, local=None, run=subprocess.run):
        self.cfg, self.local, self._run = cfg, local or LocalRunner(), run

    def run(self, cmd, stdin, cwd, env, timeout, stream=None):
        if container.no_tools(cmd) or not container.wraps(self.cfg):
            return self.local.run(cmd, stdin, cwd, env, timeout, stream)
        name = container.new_name()
        argv = container.run_argv(self.cfg, container.ready(self.cfg, run=self._run), cwd, env or {}, cmd, name=name, interactive=True)
        r = self.local.run(argv, stdin, cwd, env, timeout, stream)
        if r.timed_out:
            container.kill(self.cfg, name, run=self._run)
        return r


RUNNERS = {"local": lambda cfg: LocalRunner(), "container": ContainerRunner}  # runner.type -> factory(cfg)


def runner_for(cfg):
    """The Runner that runner.type names (config.DEFAULTS: local)."""
    kind = cfg["runner"]["type"]
    if kind not in RUNNERS:
        raise ConfigError(f"runner.type {kind!r} is not one of: {', '.join(sorted(RUNNERS))}")
    return RUNNERS[kind](cfg)


def bound(cfg):
    """claude() with the runner cfg names."""
    return functools.partial(claude, runner=runner_for(cfg))


def claude(prompt, *, cwd, step, model=None, schema=None, lean=False, system=None,
           append_system=None, tools=None, permission_mode=None, allow=None, effort=None,
           budget=None, resume=None, persist=False, timeout=3600, cost_log=None, stream_log=None, env=None,
           max_turns=None, runner=None):
    """env: the session's environment; None = os.environ without secrets (agentenv.agent_env, kit defaults).
    max_turns: --max-turns when set (spend.turns). runner: where claude runs (runner_for(cfg)); None = LocalRunner."""
    env = agent_env(None) if env is None else env
    cmd = command(model=model, schema=schema, lean=lean, system=system, append_system=append_system, tools=tools,
                  permission_mode=permission_mode, allow=allow, effort=effort, budget=budget, resume=resume,
                  persist=persist, stream=bool(stream_log), max_turns=max_turns)

    runner = LocalRunner() if runner is None else runner
    t0 = time.time()
    if stream_log:
        d = _stream(cmd, prompt, cwd=cwd, step=step, timeout=timeout, path=stream_log, env=env, runner=runner)
    else:
        r = runner.run(cmd, prompt, cwd, env, timeout)
        if r.timed_out:
            raise LLMError(f"{step}: timed out after {timeout}s")
        try:
            d = json.loads(r.stdout)
        except json.JSONDecodeError:
            raise LLMError(f"{step}: no JSON from claude (exit {r.returncode}): {(r.stderr or r.stdout)[-1500:]}")

    u = d.get("usage") or {}
    row = {
        "ts": int(t0), "step": step, "model": model, "secs": round(time.time() - t0, 1),
        "usd": round(d.get("total_cost_usd") or 0, 4), "turns": d.get("num_turns"),
        "in": u.get("input_tokens"), "cache_w": u.get("cache_creation_input_tokens"),
        "cache_r": u.get("cache_read_input_tokens"), "out": u.get("output_tokens"),
        "error": d.get("is_error"), "denied": len(d.get("permission_denials") or []),
    }
    if cost_log:
        append_jsonl(cost_log, row)
    log(f"{step}: {row['secs']}s ${row['usd']} turns={row['turns']}"
        + (f" denied={row['denied']}" if row["denied"] else ""))
    if row["denied"]:
        for den in d["permission_denials"][:5]:
            log(f"  denied: {json.dumps(den.get('tool_input', den))[:200]}")
    if d.get("is_error"):
        raise LLMError(f"{step}: {str(d.get('result'))[:1500]}")
    result = d.get("structured_output") if schema else d.get("result")
    if schema and result is None:
        raise LLMError(f"{step}: no structured output returned")
    return result, d.get("session_id")


def command(*, model=None, schema=None, lean=False, system=None, append_system=None, tools=None, permission_mode=None,
            allow=None, effort=None, budget=None, resume=None, persist=False, stream=False, max_turns=None):
    """The `claude -p` argv for a call (the prompt goes on stdin)."""
    fmt = ["stream-json", "--verbose"] if stream else ["json"]
    cmd = ["claude", "-p", "--output-format", *fmt, "--strict-mcp-config"]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    if lean:
        cmd += ["--system-prompt", system or "You are a precise, terse assistant."]
    elif append_system:
        cmd += ["--append-system-prompt", append_system]
    if tools is not None:
        cmd += ["--tools", tools]
    if permission_mode:
        cmd += ["--permission-mode", permission_mode]
    if schema:
        cmd += ["--json-schema", json.dumps(schema)]
    if budget:
        cmd += ["--max-budget-usd", str(budget)]
    if max_turns:
        cmd += ["--max-turns", str(max_turns)]
    if resume:
        cmd += ["--resume", resume]
    if not persist and not resume:
        cmd += ["--no-session-persistence"]
    if allow:
        cmd += ["--allowedTools", *allow]  # variadic: keep last; prompt goes via stdin
    return cmd


def _stream(cmd, prompt, *, cwd, step, timeout, path, runner, env=None):
    """Run claude with stream-json: log every event, print tool calls live, return the result event."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    found, other = [], []
    with path.open("a") as f:
        def line(text):
            f.write(text)
            f.flush()
            try:
                ev = json.loads(text)
            except json.JSONDecodeError:
                other.append(text)
                return
            if isinstance(ev, dict) and ev.get("type") == "result":
                found.append(ev)
            try:
                for msg in describe(ev, cwd):
                    log(f"  {step} | {msg}")
            except Exception as e:  # printing must never stop the session
                log(f"  {step} | (could not show an event: {type(e).__name__})")

        r = runner.run(cmd, prompt, cwd, env, timeout, stream=line)
    if r.timed_out:
        raise LLMError(f"{step}: timed out after {timeout}s")
    if not found:
        raise LLMError(f"{step}: no result from claude (exit {r.returncode}): {''.join(other)[-1500:]}")
    return found[-1]


def _short(value, n=100):
    value = " ".join(str(value).split())
    return value if len(value) <= n else value[: n - 3] + "..."


def _content(ev):
    """The message content blocks of an event; [] for any other shape."""
    msg = ev.get("message") if isinstance(ev, dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    return [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []


def describe(ev, cwd=None):
    """One short line per tool call, failed tool result or permission denial in a stream-json event."""
    out = []
    if not isinstance(ev, dict):
        return out
    t = ev.get("type")
    if ev.get("subtype") == "permission_denied":
        return [f"  ! denied {ev.get('tool_name') or 'tool'}: {_short(ev.get('message') or '')}"]
    for c in _content(ev):
        if t == "assistant" and c.get("type") == "tool_use":
            name, inp = c.get("name"), c.get("input") or {}
            if name == "StructuredOutput":
                continue
            arg = inp.get("file_path") or inp.get("path") or inp.get("command") or inp.get("pattern") or ""
            if cwd and isinstance(arg, str) and arg.startswith(str(cwd).rstrip("/") + "/"):
                arg = arg[len(str(cwd).rstrip("/")) + 1:]
            out.append(f"{name} {_short(arg)}".rstrip())
        elif t == "user" and c.get("type") == "tool_result" and c.get("is_error"):
            body = c.get("content")
            if isinstance(body, list):
                body = " ".join(x.get("text", "") for x in body if isinstance(x, dict))
            out.append(f"  ! {_short(body)}")
    return out


def render_log(path, cwd=None):
    """Readable lines for a saved stream log: tool calls, errors, and the final result."""
    lines = []
    for raw in Path(path).read_text().splitlines():
        try:
            ev = json.loads(raw)
        except json.JSONDecodeError:
            continue
        lines += describe(ev, cwd)
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "assistant":
            for c in _content(ev):
                if c.get("type") == "text" and c.get("text", "").strip():
                    lines.append(f"  > {_short(c['text'], 160)}")
        if ev.get("type") == "result":
            lines.append(f"= {'error' if ev.get('is_error') else 'done'}: turns={ev.get('num_turns')} "
                         f"${round(ev.get('total_cost_usd') or 0, 4)} "
                         f"denied={len(ev.get('permission_denials') or [])}")
    return lines


def step_kind(row):
    """A cost row's step without its round number: "fix-gates:2" -> "fix-gates"."""
    return (row.get("step") or "").split(":")[0]


def cost_summary(path):
    return cost_by_step(read_jsonl(path)) if Path(path).exists() else None


def cost_by_step(rows):
    """Cost rows -> {step kind: {calls, usd, secs}}."""
    by = {}
    for r in rows:
        s = by.setdefault(step_kind(r), {"calls": 0, "usd": 0.0, "secs": 0.0})
        s["calls"] += 1
        s["usd"] += r.get("usd") or 0
        s["secs"] += r.get("secs") or 0
    return by
