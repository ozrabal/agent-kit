"""Claude Code hooks: `agent-kit hook <event>` reads the hook's stdin JSON and runs gates inside
the session, so Claude fixes errors while it still has the context. No LLM. The hook log also gets
a `gates` row when Claude runs `agent-kit gates` itself during a loop run (record_gates).

Exit 2 blocks (Claude sees the message); anything else is exit 0. A hook never crashes a session:
an internal error is exit 0 with a short note."""
import fnmatch
import hashlib
import json
import os
import shlex
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import agentenv, config, gates, guardrules, kb, protect
from .parallel import flock
from .util import append_jsonl, log, main_root, read_json, read_jsonl, repo_root, sh, write_json

# Outcomes of a hook call, as logged in .agent/runs/hooks.jsonl.
PASS, BLOCK, SKIP, GIVE_UP, ERROR = "pass", "block", "skip", "give_up", "error"


def _load(cwd):
    try:
        cfg = config.load(cwd)
    except RuntimeError:  # not a git repo
        return None
    if not cfg["_configured"] and config.config_path(cfg["_root"]).exists():
        raise ValueError(f"cannot read {config.config_path(cfg['_root'])} (not a JSON object?)")
    return cfg if cfg["_configured"] else None


def _repo(cwd):
    """The checkout Claude works in (a worktree in the loop); cwd itself outside git."""
    try:
        return repo_root(cwd)
    except (RuntimeError, OSError):
        return Path(cwd)


def _agent_root(cwd):
    """The main checkout for cwd when it has an .agent/ folder (used to log a config that fails to load)."""
    try:
        root = main_root(cwd)
    except (RuntimeError, OSError):
        return None
    return root if (root / ".agent").is_dir() else None


def _outcome(outcome, code=0, msg="", out="", **row):
    """What a handler returns: (exit code, stderr message, fields for the hook log row, stdout)."""
    return code, msg, {"outcome": outcome, **row}, out


def _gates_row(report):
    return [{k: r[k] for k in ("name", "ok", "secs")} for r in report["results"]]


def post_edit(cfg, data, run=sh):
    """PostToolUse on Edit|Write|MultiEdit: run the file_gates whose `match` glob fits the edited file."""
    path = (data.get("tool_input") or {}).get("file_path")
    if not path:
        return _outcome(SKIP, note="no file_path in tool_input")
    if not cfg["file_gates"]:
        return _outcome(SKIP, file=path, note="no file_gates")
    root = _repo(data.get("cwd") or cfg["_root"]).resolve()
    try:
        rel = Path(path).resolve().relative_to(root).as_posix()
    except ValueError:
        return _outcome(SKIP, file=path, note="outside the repo")
    env, results = agentenv.gate_env(cfg), []
    for g in cfg["file_gates"]:
        if fnmatch.fnmatch(rel, g["match"]):
            g = {**g, "name": f"{g['name']} {rel}", "cmd": g["cmd"].replace("{file}", shlex.quote(rel))}
            results.append(gates.run_one(g, root, env, run=run, timeout=cfg["hooks"]["file_gate_timeout"]))
    if not results:
        return _outcome(SKIP, file=rel, note="no file_gates match")
    rep = {"results": results}
    failed = {"results": [r for r in results if not r["ok"]]}
    if not failed["results"]:
        return _outcome(PASS, file=rel, gates=_gates_row(rep))
    text = gates.render(failed)
    return _outcome(BLOCK, 2, text, file=rel, gates=_gates_row(rep), note=text)


def _check(cfg, cwd):
    gates.autofix(cfg, cwd)
    return gates.run(cfg, cwd)


def _state(cfg):
    state = read_json(config.hook_state_path(cfg), {})
    return state if isinstance(state, dict) else {}


def _update_state(cfg, change):
    """Apply change(state) to hook-state.json under a lock (hook processes run in parallel: parallel tool
    calls, sub-agents, a Stop hook running gates); written only when it changed. Returns change's result."""
    path = config.hook_state_path(cfg)
    with flock(config.runs_dir(cfg) / "hook-state.lock"):  # runs/ is gitignored on every install
        state = _state(cfg)
        before = json.dumps(state, sort_keys=True)
        result = change(state)
        if json.dumps(state, sort_keys=True) != before:
            write_json(path, state)
    return result


def stop(cfg, data, check=_check):
    """Stop: block while gates fail, but at most hooks.stop_max_blocks times in a row per session."""
    h = cfg["hooks"]
    if not h["stop_gate"]:
        return _outcome(SKIP, note="hooks.stop_gate is off")
    sid = data.get("session_id") or "-"
    blocks = _state(cfg).get(sid, 0) if data.get("stop_hook_active") else 0
    if blocks >= h["stop_max_blocks"]:  # kept until a fresh stop (stop_hook_active false) resets it
        return _outcome(GIVE_UP, blocks=blocks, note=f"gates still fail after {blocks} blocks; letting the session stop")
    rep = check(cfg, data.get("cwd") or cfg["_root"])  # seconds: outside the state lock
    if rep["ok"]:
        _update_state(cfg, lambda state: state.pop(sid, None))
        return _outcome(PASS, gates=_gates_row(rep), blocks=0)
    _update_state(cfg, lambda state: state.update({sid: blocks + 1}))
    text = gates.render(rep)
    return _outcome(BLOCK, 2, "Gates fail, fix before finishing:\n" + text,
                    gates=_gates_row(rep), blocks=blocks + 1, note=text)


def active_run(cfg, cwd):
    """state.json of the loop run whose worktree is cwd's checkout and that is still working, or None."""
    here = _repo(cwd).resolve()
    for f in config.runs_dir(cfg).glob("*/state.json"):
        s = read_json(f, {}) or {}
        if s.get("ws") and Path(s["ws"]).resolve() == here and str(s.get("status") or "").startswith((config.IMPLEMENTING, config.FIXING_REVIEW)):
            return s
    return None


EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")


def guard(cfg, data):
    """PreToolUse: keep edits in the run's worktree and off protected paths; deny risky Bash."""
    g, cwd = cfg["guard"], _cwd(cfg, data)
    tool, inp = data.get("tool_name"), data.get("tool_input") or {}
    run = active_run(cfg, cwd)
    if run is None and not g["always"]:
        return _outcome(SKIP, tool=tool, note="no active loop run")
    root = Path(run["ws"] if run else _repo(cwd)).resolve()
    if tool in EDIT_TOOLS:
        path = inp.get("file_path") or inp.get("notebook_path")
        if not path:
            return _outcome(SKIP, tool=tool, note="no file path in tool_input")
        try:
            rel = (Path(cwd) / path).resolve().relative_to(root).as_posix()
        except ValueError:
            return _deny(tool, f"{path} is outside the worktree", f"edit files inside {root}", file=path)
        p = _protected(cfg, run, root)
        why = protect.reason(rel, g["protected"], p["files"], p["allowed"])
        if why:
            return _deny(tool, f"{rel} {why}", f"edit project files inside {root} except "
                         f"{', '.join(g['protected'] + p['files'])} (unless the ticket names the file)", file=path)
        why = _test_change(cfg, tool, inp, root / rel, rel)
        if why:
            return _deny(tool, f"{rel}: {why}", "fix the code so the test passes; a test that is wrong is "
                         "changed, not skipped or deleted (say so in the PR)", file=path)
        return _outcome(PASS, tool=tool, file=path)
    if tool == "Bash":
        cmd = inp.get("command") or ""
        hit = guardrules.deny_hit(cfg, cmd)
        if hit:
            return _deny(tool, f"this command matches a guard rule ({hit})",
                         "read-only git, `agent-kit gates`, and the project's own commands. The driver "
                         "commits, pushes and opens the PR", command=cmd[:300])
        return _outcome(PASS, tool=tool, command=cmd[:300])
    return _outcome(SKIP, tool=tool, note="not a guarded tool")


def _test_change(cfg, tool, inp, file, rel):
    """Why an edit of a test file (loop.tdd.test_paths) is denied, or "": it adds a skip marker, or empties it."""
    if not guardrules.is_test_file(cfg, rel):
        return ""
    if tool == "Write":
        if not (inp.get("content") or "").strip():
            return "emptying a test file deletes it" if file.is_file() else ""
        pairs = [(file.read_text(errors="replace") if file.is_file() else "", inp.get("content"))]
    elif tool == "MultiEdit":
        pairs = [(e.get("old_string"), e.get("new_string")) for e in inp.get("edits") or []]
    else:
        pairs = [(inp.get("old_string"), inp.get("new_string") or inp.get("new_source"))]
    return f"it adds a test skip or focus ({guardrules.SKIP_NAMES})" \
        if any(guardrules.skip_added(o, n) for o, n in pairs) else ""


def _protected(cfg, run, root):
    """The run's recorded `protected` {files, allowed}; outside a run (guard.always) the tracked gate files."""
    if run and run.get("protected"):
        return run["protected"]
    return {"files": protect.gate_files(cfg, protect.tracked_files(cfg, root)), "allowed": []}


def _deny(tool, why, allowed, **row):
    msg = f"agent-kit guard: blocked {tool}: {why}. Allowed instead: {allowed}."
    return _outcome(BLOCK, 2, msg, tool=tool, note=msg, **row)


HINT = ("Before exploring the repo for a task, run `agent-kit kb context \"<task>\"` (or `#<issue>`): "
        "likely files, past tickets, gotchas and the full rules for those files.")


def _cwd(cfg, data):
    return data.get("cwd") or cfg["_root"]


def _digest_and_hint(cfg, cwd):
    """For sessions without a context pack: the rules digest (if any) and how to get a pack."""
    f = kb.kdir(cfg, _repo(cwd)) / "rules-digest.md"
    digest = f.read_text().strip() if f.exists() else ""
    return "\n\n".join(x for x in (digest, HINT) if x), "digest" if digest else "hint only"


def session_start(cfg, data):
    """SessionStart (stdout goes into Claude's context): the rules digest and a kb hint, except in a loop
    run, whose prompt already has the context pack."""
    cwd = _cwd(cfg, data)
    if active_run(cfg, cwd):
        return _outcome(SKIP, note="loop run: the prompt has the pack")
    text, note = _digest_and_hint(cfg, cwd)
    return _outcome(PASS, out=text, note=note)


def subagent_start(cfg, data):
    """SubagentStart: give the sub-agent the run's context pack (context.md), or the digest outside a run.
    It can only add context (JSON additionalContext), not block."""
    cwd = _cwd(cfg, data)
    run = active_run(cfg, cwd)
    pack = config.runs_dir(cfg) / str(run["number"]) / "context.md" if run else None
    if pack and pack.exists():
        text, note = pack.read_text(), f"context pack of #{run['number']}"
    else:
        text, note = _digest_and_hint(cfg, cwd)
    out = json.dumps({"hookSpecificOutput": {"hookEventName": "SubagentStart", "additionalContext": text}})
    return _outcome(PASS, out=out, agent=data.get("agent_type"), note=note)


REPEAT_WINDOW = 600  # seconds: identical failures older than this do not count
REPEAT_KEY = "repeat:"  # hook-state.json key prefix per session (the Stop counters use the bare session id)


def call_hash(tool, tool_input):
    """Hash of tool name + input; the input is never stored. Bash is normalised: its free-text `description`
    (rewritten on a retry) is dropped and whitespace in `command` collapsed. Other tools count as given."""
    inp = tool_input or {}
    if tool == "Bash" and isinstance(inp, dict):
        inp = {k: v for k, v in inp.items() if k != "description"}
        if isinstance(inp.get("command"), str):
            inp["command"] = " ".join(inp["command"].split())
    return hashlib.sha256(json.dumps([tool, inp], sort_keys=True).encode()).hexdigest()


def _times(value, t):
    """The failure times of one hash within REPEAT_WINDOW of t; anything malformed is dropped."""
    if not isinstance(value, list):
        return []
    return [s for s in value if isinstance(s, (int, float)) and t - s <= REPEAT_WINDOW]


def _count_failure(state, key, h, t):
    """Prune every session's old (or malformed) repeat entries, add this failure; its count in the window."""
    for k in [k for k in state if k.startswith(REPEAT_KEY)]:
        kept = {x: _times(ts, t) for x, ts in state[k].items()} if isinstance(state[k], dict) else {}
        kept = {x: ts for x, ts in kept.items() if ts}
        if kept:
            state[k] = kept
        else:
            del state[k]
    times = state.setdefault(key, {}).setdefault(h, [])
    times.append(t)
    return len(times)


def repeat(cfg, data, now=time.time):
    """PostToolUseFailure: count identical failed calls per session (hashes only, in hook-state.json); from
    the hooks.repeat_limit-th within REPEAT_WINDOW on, tell Claude to stop retrying and diagnose."""
    limit, tool = cfg["hooks"]["repeat_limit"], data.get("tool_name")
    if limit <= 0:
        return _outcome(SKIP, tool=tool, note=f"hooks.repeat_limit is {limit}: off")
    t, h = now(), call_hash(tool, data.get("tool_input"))
    key = REPEAT_KEY + (data.get("session_id") or "-")
    count = _update_state(cfg, lambda state: _count_failure(state, key, h, t))
    row = {"tool": tool, "hash": h[:12], "count": count}
    if count < limit:
        return _outcome(PASS, **row)
    text = (f"agent-kit: this exact {tool} call has failed {count} times in the last "
            f"{REPEAT_WINDOW // 60} minutes. Stop retrying it. Diagnose the cause first (read the error, check "
            "the paths, inputs and assumptions), then change the approach.")
    out = json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUseFailure", "additionalContext": text}})
    return _outcome(BLOCK, out=out, note=f"same {tool} call failed {count} times: told to diagnose", **row)


EVENTS = {"post-edit": post_edit, "stop": stop, "guard": guard, "session-start": session_start,
          "subagent-start": subagent_start, "repeat": repeat}

# What `agent-kit hooks install` writes into .claude/settings.json: {Claude event: (matcher, our event)}.
SETTINGS = {"PostToolUse": ("Edit|Write|MultiEdit", "post-edit"), "Stop": (None, "stop"),
            "PreToolUse": ("|".join(EDIT_TOOLS) + "|Bash", "guard"), "SessionStart": (None, "session-start"),
            "SubagentStart": (None, "subagent-start"), "PostToolUseFailure": (None, "repeat")}


def command(event):
    return f"agent-kit hook {event}"


def _ours(h):
    return h.get("command") in {command(e) for e in EVENTS}


def unmerge(settings):
    """settings without agent-kit's hooks; empty groups and events are dropped."""
    hk = settings.get("hooks") or {}
    for event in list(hk):
        groups = []
        for g in hk[event]:
            g["hooks"] = [h for h in g.get("hooks", []) if not _ours(h)]
            if g["hooks"]:
                groups.append(g)
        if groups:
            hk[event] = groups
        else:
            del hk[event]
    if "hooks" in settings and not hk:
        del settings["hooks"]
    return settings


def merge(settings):
    """settings with agent-kit's hooks added once; other hooks and keys are kept."""
    settings = unmerge(settings)
    hk = settings.setdefault("hooks", {})
    for event, (matcher, ours) in SETTINGS.items():
        group = {"matcher": matcher} if matcher else {}
        group["hooks"] = [{"type": "command", "command": command(ours)}]
        hk.setdefault(event, []).append(group)
    return settings


def settings_path(root=None):
    """<root>/.claude/settings.json, or the user's ~/.claude/settings.json when root is None."""
    return (Path(root) if root else Path.home()) / ".claude" / "settings.json"


def missing(settings):
    """Claude events whose agent-kit hook is not in settings."""
    hk = (settings or {}).get("hooks") or {}
    return sorted(event for event, (_, ours) in SETTINGS.items()
                  if not any(h.get("command") == command(ours) for g in hk.get(event, []) for h in g.get("hooks", [])))


GUARD_EVENT = "PreToolUse"


def committed_settings(cfg, root, run=sh):
    """.claude/settings.json at <remote>/<base> (what every loop worktree checks out, after a fetch), or {}."""
    remote, base = cfg["branch"]["remote"], cfg["branch"]["base"]
    run(["git", "fetch", "-q", remote, base], cwd=root, check=False)
    r = run(["git", "show", f"{remote}/{base}:.claude/settings.json"], cwd=root, check=False)
    try:
        got = json.loads(r.stdout) if r.returncode == 0 else {}
    except json.JSONDecodeError:
        return {}
    return got if isinstance(got, dict) else {}


def guard_refusal(cfg, root, user_settings=None, run=sh):
    """Why `run` / `address` must not start, or "": the guard hook is in neither the settings committed at
    <remote>/<base> nor the user's settings (sessions read both). guard.required: false turns this off."""
    if not cfg["guard"]["required"]:
        return ""
    user = read_json(user_settings or settings_path(), {}) or {}
    if any(GUARD_EVENT not in missing(s) for s in (user, committed_settings(cfg, root, run))):
        return ""
    base = f"{cfg['branch']['remote']}/{cfg['branch']['base']}"
    return (f"the guard hook ({GUARD_EVENT}: `{command('guard')}`) is not in .claude/settings.json on {base} nor in "
            f"{settings_path()}: run `agent-kit hooks install`, commit and push .claude/settings.json; or set "
            "guard.required: false to run unguarded")


def installed(settings):
    return not missing(settings)


def render_row(row, cwd=None):
    """One readable line for a hook log row, for `agent-kit log` and the live run output."""
    f = _relative(row.get("file") or "", cwd)
    if row.get("command"):
        f = f"`{row['command'][:80]}`"
    if row.get("tool"):
        f = f"{row['tool']} {f}".strip()
    head = f"hook {row.get('event')}{' ' + f if f else ''}: {str(row.get('outcome')).upper()}"
    if row.get("event") == "stop" and row.get("outcome") in (BLOCK, GIVE_UP):
        head += f" #{row.get('blocks')}"
    if row.get("event") == "repeat" and row.get("count"):
        head += f" x{row['count']}"
    parts = [head] + [f"{g['name']}={'ok' if g['ok'] else 'FAIL'}" for g in row.get("gates") or []]
    line = " ".join(parts) + f" ({row.get('secs')}s)"
    note = (row.get("note") or "").strip().splitlines()
    return line + (f" | {note[0]}" if note else "")


LOG_NAME = "hooks.jsonl"


def log_path(cfg):
    return config.runs_dir(cfg) / LOG_NAME


def _inside(path, folder):
    path, folder = str(path or ""), str(folder or "").rstrip("/")
    return bool(path and folder) and (path == folder or path.startswith(folder + "/"))


def _relative(path, folder):
    return path[len(str(folder).rstrip("/")) + 1:] if folder and _inside(path, folder) and path != str(folder) else path


def rows_for(rows, state, step=None):
    """Hook rows of one ticket run: by the Claude session ids it recorded (state["sessions"]), so tickets
    sharing a folder stay apart; runs from before sessions were recorded match by worktree folder. A row
    without a session id (an `agent-kit gates` call that got none from Claude) matches by run key, for no step."""
    sessions = [s for s in state.get("sessions") or [] if step is None or s["step"] == step]
    if sessions or state.get("sessions"):
        ids = {s["id"] for s in sessions}
        key = state.get("key") if step is None else None
        return [r for r in rows if r.get("session") in ids or (key and not r.get("session") and r.get("key") == key)]
    return [] if step else [r for r in rows if _inside(r.get("cwd"), state.get("ws"))]


def read_rows(cfg):
    return read_jsonl(log_path(cfg))


@contextmanager
def watch(cfg, ws, step, every=1.0):
    """While the block runs, print each new hook row from a session in ws as `<step> | hook ...`.
    Reads bytes, so offsets stay right for any text; a read error is reported once and ends the watch."""
    path, done = log_path(cfg), threading.Event()
    start = path.stat().st_size if path.exists() else 0

    def read_new(pos):
        try:
            with path.open("rb") as f:
                f.seek(pos)
                chunk = f.read()
        except FileNotFoundError:
            return pos, []
        whole = chunk[: chunk.rfind(b"\n") + 1]  # only complete lines
        return pos + len(whole), whole.decode("utf-8", "replace").splitlines()

    def tail():
        pos = start
        try:
            while True:
                last = done.wait(every)
                pos, lines = read_new(pos)
                for line in lines:
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if _inside(row.get("cwd"), ws):
                        log(f"  {step} | {render_row(row, cwd=ws)}")
                if last:  # one read after the session ended: its hooks have all finished by then
                    return
        except Exception as e:
            log(f"  {step} | live hook output stopped ({type(e).__name__}: {e}); see `agent-kit log`")

    t = threading.Thread(target=tail, daemon=True)
    t.start()
    try:
        yield
    finally:
        done.set()
        t.join()


def _log(cfg, event, data, row, t0):
    row = {"ts": int(t0), "event": event, "session": data.get("session_id"), "cwd": data.get("cwd"),
           **row, "secs": round(time.time() - t0, 2)}
    if row.get("note"):
        row["note"] = row["note"][: cfg["hooks"]["note_chars"]]
    append_jsonl(log_path(cfg), row)


def record_gates(cfg, cwd, report, t0, env=None):
    """`agent-kit gates` run inside an active loop run's worktree (Claude checking its own work): one `gates`
    row in hooks.jsonl, BLOCK with the failures as note, else PASS. Outside a run nothing is logged.
    The row carries Claude's session id (CLAUDE_CODE_SESSION_ID) and the run key, so rows_for finds it.
    Never raises, like a hook: returns a message for stderr when the row could not be written, else None."""
    try:
        state = active_run(cfg, cwd)
        if state is None:
            return None
        failed = {"results": [r for r in report["results"] if not r["ok"]]}
        row = _outcome(BLOCK, note=gates.render(failed)) if failed["results"] else _outcome(PASS)
        env = os.environ if env is None else env
        data = {"session_id": env.get("CLAUDE_CODE_SESSION_ID"), "cwd": str(cwd)}
        _log(cfg, "gates", data, {**row[2], "key": state.get("key"), "gates": _gates_row(report)}, t0)
    except Exception as e:  # the gate output matters more than the log row
        return f"agent-kit gates: could not log this gates run ({type(e).__name__}: {e})"
    return None


def main(event, raw, load=_load, agent_root=_agent_root, **deps):
    """(exit code, message for stderr, text for stdout). Every call in a repo with .agent/ is logged to
    .agent/runs/hooks.jsonl, also when the config fails to load. deps go to the event handler (fakes in tests)."""
    t0, cfg, data = time.time(), None, {}
    try:
        data = json.loads(raw or "{}")
        cfg = load(data.get("cwd"))
        if cfg is None:  # not an agent-kit repo: nothing to do, nothing to log
            return 0, "", ""
        handler = EVENTS.get(event)
        if handler is None:
            raise ValueError(f"unknown event {event!r} (known: {', '.join(EVENTS)})")
        code, msg, row, out = handler(cfg, data, **deps)
    except Exception as e:  # a hook must never break the session
        code, msg, row, out = _outcome(ERROR, note=f"{type(e).__name__}: {str(e)[:300]}")
        if cfg is None:
            root = agent_root(data.get("cwd")) if isinstance(data, dict) else None
            cfg = {"_root": str(root), "hooks": config.DEFAULTS["hooks"]} if root else None
    if not msg and row["outcome"] in (ERROR, GIVE_UP):
        msg = f"agent-kit hook {event}: {row['note']}"
    if cfg is not None:
        try:
            _log(cfg, event, data if isinstance(data, dict) else {}, row, t0)
        except Exception as e:  # logging must not break the session either
            msg = (msg + "\n" if msg else "") + f"agent-kit hook {event}: could not write the hook log ({e})"
    return code, msg, out


def install(path):
    write_json(path, merge(read_json(path, {}) or {}))
    log(f"hooks installed in {path}")


def uninstall(path):
    if path.exists():
        write_json(path, unmerge(read_json(path, {}) or {}))
        log(f"agent-kit hooks removed from {path}")
