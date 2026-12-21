"""Runnable acceptance checks (#56): each `Check:` command of a ticket must fail on the base (a temporary worktree
at upstream, like the TDD check) and pass on the branch. Plain git and subprocess; no LLM."""
import shlex
import subprocess
import time

from . import agentenv, container, stale, tdd
from .util import out

PROVEN, PASSES_ON_BASE, FAILS_ON_BRANCH, SKIPPED = "proven", "passes_on_base", "fails_on_branch", "skipped"


def run(cmd, cwd, env, timeout, cfg=None):
    """{code, secs} of a check command run without a shell; code None on timeout. A command that cannot start is
    broken: not found 127, any other OS error 126. cfg in container mode: it runs in the container."""
    t0 = time.time()
    try:
        if cfg and container.wraps(cfg):
            code = container.Command(cfg)(shlex.split(cmd), cwd=cwd, check=False, env=env, timeout=timeout).returncode
        else:  # no shell, so not util.sh (a string would go through one)
            code = subprocess.run(shlex.split(cmd), cwd=cwd, env=env, capture_output=True, text=True,
                                  timeout=timeout).returncode
    except FileNotFoundError:
        code = 127
    except OSError:
        code = 126
    except subprocess.TimeoutExpired:
        code = None
    return {"code": code, "secs": round(time.time() - t0, 1)}


def _how(side, where):
    code = side["code"]
    if code is None:
        return f"timed out after {side['secs']}s {where}"
    if code in stale.BROKEN:
        return f"{stale.broken_text(code)} {where}"
    return f"exit {code} {where}"


def _secs(result):
    """Seconds both sides of a check result took."""
    return round(sum((s or {}).get("secs") or 0 for s in (result.get("base"), result.get("branch"))), 1)


def unproven(rows):
    """The check results that did not prove the change (refused, skipped, passes on base, fails on the branch)."""
    return [r for r in rows if r["status"] != PROVEN]


def prove(cfg, ws, upstream, cmds, base_cache, environ=None):
    """[{cmd, base, branch, status, reason}] for each command, in order: proven (fails on base -> passes on the
    branch), passes_on_base, fails_on_branch (exit 0 only passes; broken or timed out says so) or skipped (setup
    failed on base). base_cache {"<upstream sha> <cmd>": base side} keeps base results across review rounds; the
    base worktree is made only when a command misses it and is always removed."""
    env, timeout = agentenv.gate_env(cfg, environ), cfg["loop"]["check_timeout"]
    sha = out(["git", "rev-parse", upstream], cwd=ws).strip()
    todo = [c for c in cmds if f"{sha} {c}" not in base_cache]
    if todo:
        with tdd.base_worktree(cfg, ws, upstream, env, "check") as (base, failed):
            for c in todo:
                base_cache[f"{sha} {c}"] = {"code": None, "secs": 0, "skipped": failed} if failed \
                    else run(c, base, env, timeout, cfg=cfg)
    results = []
    for c in cmds:
        b = base_cache[f"{sha} {c}"]
        r = {"cmd": c, "base": b, "branch": None}
        if b.get("skipped"):
            results.append({**r, "status": SKIPPED, "reason": b["skipped"]})
            continue
        br = r["branch"] = run(c, ws, env, timeout, cfg=cfg)
        if b["code"] == 0:
            results.append({**r, "status": PASSES_ON_BASE, "reason": "the check passes without the change (exit 0 on base)"})
        elif br["code"] == 0:
            results.append({**r, "status": PROVEN, "reason": f"{_how(b, 'on base')} -> passes on the branch"})
        else:
            results.append({**r, "status": FAILS_ON_BRANCH, "reason": f"the check fails: {_how(br, 'on the branch')}"})
    return results


REFUSED = "refused"


def refused(cmds_why):
    """The failure of a ticket whose `Check:` commands the allowlist refuses ([(cmd, why)], refused ones only), or
    None: never run, no fix rounds (the agent cannot change the ticket)."""
    if not cmds_why:
        return None
    return {"reason": "a ticket `Check:` command is not allowed: " + "; ".join(f"`{c}`: {w}" for c, w in cmds_why),
            "details": "The check was not run. Change the ticket's `Check:` line (allowed: the implement allowlist "
                       "rules, no shell operators, no guard.deny_bash match), then restart the ticket."}


def finding(result):
    """A blocking review finding for a check that does not prove the change (by: script), else None."""
    if result["status"] not in (PASSES_ON_BASE, FAILS_ON_BRANCH):
        return None
    fix = ("make the change the check tests: it passes on base, so the work may be done already or the check is "
           "too weak (tell the human in concerns)" if result["status"] == PASSES_ON_BASE
           else "make the check pass on the branch")
    return {"severity": "major", "file": "-", "issue": f"`{result['cmd']}`: {result['reason']}", "fix": fix,
            "by": "script"}


def log_line(result):
    """The run log line of one check result."""
    if result["status"] == REFUSED:
        return f"check: `{result['cmd']}` REFUSED ({result['reason']}): not run"
    return f"check: `{result['cmd']}` {result['status'].upper()} ({result['reason']}, {_secs(result)}s)"


def last(rows):
    """The rows of the last round recorded in state.json `checks` (command order kept); [] when none."""
    rows = rows or []
    rnd = max((r.get("round") or 0 for r in rows), default=None)
    return [r for r in rows if (r.get("round") or 0) == rnd]


def _sides(r):
    if r["status"] == REFUSED:
        return "not run"
    sides = [f"{name} {'timed out' if s['code'] is None else 'exit %s' % s['code']}"
             for name, s in (("base", r.get("base")), ("branch", r.get("branch"))) if s and not s.get("skipped")]
    return ", ".join(sides + [f"{_secs(r)}s"])


def evidence_lines(rows):
    """The PR's Evidence lines (script-written) for check results."""
    return [f"- Check `{r['cmd']}`: {r['status'].replace('_', ' ').upper()}: {r['reason']} ({_sides(r)})" for r in rows]


def gates_line(rows):
    """The PR's `## Gates` line for the last round's results, None without checks."""
    if not rows:
        return None
    bad = unproven(rows)
    skipped = [r for r in bad if r["status"] == SKIPPED]
    proven = f"{len(rows) - len(bad)} of {len(rows)} proven"
    if not bad:
        return f"Checks: {proven} (fail on base, pass on the branch)"
    if len(skipped) == len(bad):  # no finding: the base could not be set up
        return f"Checks: {proven} ({len(skipped)} skipped: {skipped[0]['reason']})"
    return f"Checks: FAIL: {proven}: " + ", ".join(f"`{r['cmd']}`" for r in bad)
