"""The ticket loop as an ordered list of stages, no git or tracker calls: the Stage protocol, the order with loop.stages applied
(disable optional stages, add a project stage after a named point), the runner and the `agent-kit log` lines.

A stage's run(ctx) returns a Result: DONE (go on), REVIEW (pause: someone has to answer first) or BLOCKED (the
ticket cannot be finished; a `final` stage such as ship still runs). Every result is one stamped row in state.json
`stages`; a `resumable` stage whose last row was recorded at the same worktree head is not run again, so a run
that crashed after it resumes at the next stage. The built-in stages live in loop.py (they call Loop methods)."""
import time
from dataclasses import dataclass

from .util import log

DONE, REVIEW, BLOCKED, SKIPPED = "done", "review", "blocked", "skipped"
BUILTIN = ("workspace", "triage", "plan", "implement", "questions", "quality", "ship")  # loop.py's stages, in order
OPTIONAL = ("triage",)  # built-in stages loop.stages.disable may skip


@dataclass
class Result:
    status: str
    reason: str = ""
    owner: str = None  # who unblocks it: "user", "loop" (a later pass) or "ticket" (another ticket)
    details: str = ""
    data: dict = None  # kept in the row and given back on replay (quality: the whole failure)
    stage: str = None  # set by run_all: the stage that returned it


class Stage:
    """name; optional: loop.stages.disable may skip it; final: runs even after a BLOCKED result; resumable: a
    DONE or BLOCKED row at the same worktree head is replayed instead of running again."""
    name = ""
    optional = False
    final = False
    resumable = False

    def run(self, ctx):
        raise NotImplementedError


class Added(Stage):
    """A project stage from loop.stages.add: a command (`run`) or a lean prompt (`prompt`). call(entry, ctx) does
    the work (the Loop gives it) and returns a Result."""
    optional = True
    resumable = True

    def __init__(self, entry, call=None):
        self.entry, self.name, self.call = entry, entry["name"], call

    def run(self, ctx):
        return self.call(self.entry, ctx)


def _check_add(names, add):
    """(valid loop.stages.add entries, messages for the others) against these built-in stage names."""
    ok, msgs, taken, points = [], [], set(names), set(names[:-1])  # the last stage (ship) opens the PR: nothing after it
    for a in add or []:
        n = a.get("name")
        if not n or n in taken:
            msgs.append(f"loop.stages.add: name `{n}` is taken" if n else "loop.stages.add: an entry has no name")
            continue
        taken.add(n)
        if a.get("after") not in points:
            msgs.append(f"loop.stages.add: `{n}` goes after `{a.get('after')}`, which is no stage before the last")
        elif a.get("run") and a.get("prompt"):
            msgs.append(f"loop.stages.add: `{n}` has both run and prompt")
        elif not (a.get("run") or a.get("prompt")):
            msgs.append(f"loop.stages.add: `{n}` needs run or prompt")
        else:
            ok.append(a)
            points.add(n)
    return ok, msgs


def problems(names, core, spec):
    """What is wrong in loop.stages for these built-in stage names (core: the ones that cannot be disabled)."""
    spec = spec or {}
    ok, msgs = _check_add(names, spec.get("add"))
    known = set(names) | {a["name"] for a in ok}
    for n in spec.get("disable") or []:
        if n in core:
            msgs.append(f"loop.stages.disable: `{n}` is not optional")
        elif n not in known:
            msgs.append(f"loop.stages.disable: `{n}` is no stage")
    return msgs


def order(builtin, spec, call=None):
    """The stages to run: builtin with each valid loop.stages.add entry placed after its point (entries added
    after the same point keep their config order). Entries problems() names are left out."""
    seq = list(builtin)
    names = [s.name for s in seq]
    for a in _check_add(names, (spec or {}).get("add"))[0]:
        at = [s.name for s in seq].index(a["after"]) + 1
        while at < len(seq) and isinstance(seq[at], Added) and seq[at].entry.get("after") == a["after"]:
            at += 1
        seq.insert(at, Added(a, call))
    return seq


def disabled(stage, spec):
    return stage.optional and stage.name in ((spec or {}).get("disable") or [])


def last(rows, name):
    return next((r for r in reversed(rows or []) if r.get("stage") == name), None)


def _row(stage, res, head):
    row = {"ts": int(time.time()), "stage": stage.name, "result": res.status}
    row.update({k: v for k, v in (("reason", res.reason), ("owner", res.owner), ("details", res.details[:3000]), ("data", res.data),
                                  ("head", head if stage.resumable else None)) if v})
    return row


def run_all(seq, ctx, rec, spec):
    """Run seq in order. rec: .rows (state.json `stages`), .head (worktree head, may be a property), .record(row).
    Stops at the first REVIEW; after a BLOCKED only `final` stages run. Returns the Result that stopped the run
    (its .stage set), or the last DONE."""
    stop = Result(DONE)
    for s in seq:
        if stop.status == REVIEW:
            break
        if stop.status == BLOCKED and not s.final:
            continue
        if disabled(s, spec):
            rec.record(_row(s, Result(SKIPPED, "disabled in loop.stages"), None))
            log(f"stage {s.name}: skipped (disabled in loop.stages)")
            continue
        prev = last(rec.rows, s.name) if s.resumable else None
        if prev and prev["result"] in (DONE, BLOCKED) and prev.get("head") and prev["head"] == rec.head:
            res = Result(prev["result"], prev.get("reason", ""), prev.get("owner"), prev.get("details", ""), prev.get("data"))
            log(f"stage {s.name}: {prev['result']} at this head before; resuming after it")
        else:
            try:
                res = s.run(ctx)
            except Exception as e:  # the caller handles it; the row says where the ticket stopped
                status = getattr(e, "stage_status", BLOCKED)  # loop.Injected: a pause for a person, not a failure
                rec.record(_row(s, Result(status, str(e)[:500], "user" if status == REVIEW else None), None))
                raise
            rec.record(_row(s, res, rec.head))
        res.stage = s.name
        if res.status != DONE:
            log(f"stage {s.name}: {res.status}" + (f" ({res.reason[:200]})" if res.reason else ""))
        if not s.final or stop.status == DONE:
            stop = res
    return stop


def config_problems(spec):
    """problems() for the built-in stages."""
    return problems(list(BUILTIN), set(BUILTIN) - set(OPTIONAL), spec)


def lines(rows):
    """`agent-kit log` lines: one per recorded stage result."""
    out = []
    for r in rows or []:
        why = "; ".join(x for x in (r.get("reason", "")[:200], r.get("owner") and f"unblock: {r['owner']}") if x)
        out.append(f"{r['stage']}: {r['result']}" + (f" ({why})" if why else ""))
    return out
