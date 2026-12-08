"""Spend caps per ticket and per run, gate-fix rounds per ticket and turn limits per step (#45).

Per call `budget_usd.<step>` goes to `--max-budget-usd`. On top of it, budget_usd.ticket_max caps what one ticket
may spend (its cost.jsonl) and budget_usd.run_max what one `agent-kit run` may spend (every ticket's cost.jsonl
since the run started, parallel children included). Pure, except the readers of the cost logs on disk.
"""
import math
from pathlib import Path

from .llm import step_kind
from .util import read_jsonl

RUN_START_ENV = "AGENT_KIT_RUN_START"  # the parent run's start (unix ts), set for parallel children
MIN_CALL_USD = 0.01  # less than this left: no call (--max-budget-usd would get 0 and mean no limit)


class CapReached(RuntimeError):
    """A cap leaves nothing for the next call. Not an LLMError: callers must not retry in a fresh session."""

    def __init__(self, stop):
        super().__init__(cap_text(stop))
        self.stop = stop


def cap_text(stop):
    """The total spent and the cap, for the log, the PR and the needs_human comment."""
    return f"spend cap reached: {usd(stop['spent'])} spent of budget_usd.{stop['cap']} {usd(stop['max'])}"


def allowance(step_budget, ticket_spent, ticket_max, run_spent=0.0, run_max=None):
    """What the next call may spend: {"budget", "stop"}. budget = the step budget, lowered to what the tighter cap
    leaves (down to the cent); stop = {cap, spent, max} when less than MIN_CALL_USD is left (budget is then 0)."""
    budget = step_budget
    for cap, used, most in (("ticket_max", ticket_spent, ticket_max), ("run_max", run_spent, run_max)):
        if most is None:
            continue
        left = most - used
        if left < MIN_CALL_USD:
            return {"budget": 0, "stop": {"cap": cap, "spent": used, "max": most}}
        if left < budget:
            budget = math.floor(round(left * 100, 6)) / 100
    return {"budget": budget, "stop": None}


def turns(cfg, step):
    """limits.max_turns for a step: its kind ("fix-gates"), else its group ("fix"); None = no limit."""
    kind, table = step_kind({"step": step}), cfg["limits"]["max_turns"]
    return table.get(kind) or table.get(kind.split("-")[0])


def override_baseline(state):
    """Where a ticket's spend cap, gate-fix rounds and escalation count from: your last `agent-kit address`
    override of needs_human ({since: its ts, fix_rounds: the count then}), else the ticket's start."""
    last = (state.get("overrides") or [{}])[-1]
    return {"since": last.get("ts"), "fix_rounds": last.get("fix_rounds") or 0}


def fix_rounds_left(state, most):
    """Gate-fix rounds left of loop.max_fix_rounds_ticket (most), counted from the override baseline."""
    return max(0, most - (state.get("fix_rounds") or 0) + override_baseline(state)["fix_rounds"])


def against_cap(state, cost_log, cfg, total):
    """A ticket's total for `status` and the ship log: "$x/$cap", or with an override what counts since then."""
    most, since = cfg["budget_usd"]["ticket_max"], override_baseline(state)["since"]
    if not most:
        return f"${total:.2f}"
    if since is None:
        return f"${total:.2f}/{usd(most)}"
    return f"${total:.2f} (${ticket_spent(cost_log, since):.2f}/{usd(most)} since your override)"


def ticket_spent(cost_log, since=None):
    """USD in a ticket's cost.jsonl (rows at or after since, when given)."""
    rows = read_jsonl(cost_log) if Path(cost_log).exists() else []
    return sum(r.get("usd") or 0 for r in rows if since is None or (r.get("ts") or 0) >= since)


def run_spent(runs_dir, since):
    """USD of one run: the rows at or after since in every ticket's cost.jsonl (.agent/runs/<n>/). Another
    agent-kit run in the same repo at the same time counts too."""
    d = Path(runs_dir)
    dirs = [p for p in d.iterdir() if p.is_dir() and p.name.isdigit()] if d.is_dir() else []
    return sum(ticket_spent(p / "cost.jsonl", since) for p in dirs)


def usd(v):
    """$x.xx, or "none" for no cap."""
    return "none" if v is None else f"${v:.2f}"


def _positive(v, whole=False):
    ok = isinstance(v, int) if whole else isinstance(v, (int, float))
    return ok and not isinstance(v, bool) and v > 0


def line(cfg):
    """`run --dry-run` and `doctor`: the caps, gate-fix round limits and turn limits in effect."""
    b, lp, limits = cfg["budget_usd"], cfg["loop"], cfg["limits"]["max_turns"]
    return (f"ticket_max {usd(b['ticket_max'])}, run_max {usd(b['run_max'])}; gate-fix rounds "
            f"{lp['max_fix_rounds']} per pass, {lp['max_fix_rounds_ticket']} per ticket; max_turns "
            + (", ".join(f"{k} {v}" for k, v in limits.items()) or "none"))


def problem(cfg):
    """Why the caps look wrong, or "": a malformed value, or a cap that cuts a step or ends a run early."""
    b, lp, bad = cfg["budget_usd"], cfg["loop"], []
    for k in ("ticket_max", "run_max"):
        if b[k] is not None and not _positive(b[k]):
            bad.append(f"budget_usd.{k} must be a positive number or null")
    ok = {k: _positive(b[k]) for k in ("ticket_max", "run_max")}
    if ok["ticket_max"] and b["ticket_max"] < b["implement"]:
        bad.append(f"budget_usd.ticket_max ({usd(b['ticket_max'])}) is below budget_usd.implement "
                   f"({usd(b['implement'])}): implement starts with a lowered budget")
    if ok["run_max"] and ok["ticket_max"] and b["run_max"] < b["ticket_max"]:
        bad.append(f"budget_usd.run_max ({usd(b['run_max'])}) is below budget_usd.ticket_max "
                   f"({usd(b['ticket_max'])}): one ticket can end the run")
    if not _positive(lp["max_fix_rounds_ticket"], whole=True):
        bad.append("loop.max_fix_rounds_ticket must be a positive whole number")
    elif lp["max_fix_rounds_ticket"] < lp["max_fix_rounds"]:
        bad.append(f"loop.max_fix_rounds_ticket ({lp['max_fix_rounds_ticket']}) is below loop.max_fix_rounds "
                   f"({lp['max_fix_rounds']})")
    for k, v in cfg["limits"]["max_turns"].items():
        if not _positive(v, whole=True):
            bad.append(f"limits.max_turns.{k} must be a positive whole number")
    return "; ".join(bad)
