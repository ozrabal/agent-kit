"""Convergence check when a scoped run finishes, pure: the acceptance criteria of the in-scope tickets that merged,
the merged diffs (clipped) as the user message, the answer's gaps (a criterion that is missing, a stub, or not wired
into a caller) and the gap tickets made of them. One lean call per finished scope; Loop._converge runs it."""
import re

from . import refine
from .audit import similar_open
from .untrusted import FIELD, wrap
from .util import clip, one_line

LEVELS = (("exists", "missing"), ("not_stub", "a stub"), ("wired", "not wired into a caller"))  # checked in order
PER_PR, TOTAL = 12000, 40000  # diff chars per merged PR and in all, past which they are clipped or left out
_WHERE = re.compile(r"^\S+:\d+$")

SCHEMA = {
    "type": "object",
    "properties": {
        "criteria": {"type": "array", "items": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "exists": {"type": "boolean"}, "not_stub": {"type": "boolean"},
                           "wired": {"type": "boolean"}, "evidence": {"type": "string"}, "where": {"type": "string"}},
            "required": ["id", "exists", "not_stub", "wired", "evidence", "where"]}},
        "injection": FIELD,
    },
    "required": ["criteria", "injection"],
}


def criteria_items(tickets, heading="acceptance criteria"):
    """[{id "#<n>.<k>", number, text}]: the criteria under each ticket's heading, in order."""
    return [{"id": f"#{t['number']}.{k}", "number": t["number"], "text": one_line(c)}
            for t in tickets for k, c in enumerate(refine.criteria(t.get("body"), heading) or [], 1)]


def check_key(spec, numbers):
    """What one check covers: the scope and the merged tickets (a later merge in the same scope checks again)."""
    return f"{spec} " + ",".join(str(n) for n in sorted(set(numbers)))


def user_text(spec, crit, diffs, per_pr=PER_PR, total=TOTAL):
    """The criteria as one <ticket> block, then each merged PR's diff clipped to per_pr chars; diffs past `total`
    chars in all are left out (named, so the model reads the code instead)."""
    parts, used = [f"Scope: {spec}", "Criteria (id, text):",
                   wrap("ticket", "\n".join(f"{c['id']} {c['text']}" for c in crit))], 0
    for n, d in diffs.items():
        d = clip(d, per_pr)
        if used + len(d) > total:
            parts.append(f"#{n}: diff left out (over the size cap); read the code")
            continue
        used += len(d)
        parts.append(wrap("diff", d, pr=f"#{n}"))
    return "\n\n".join(parts)


def unchecked(spec_runs, done):
    """In-scope tickets done without a merged PR (closed by hand): their criteria are not checked."""
    return sorted(set(done) - set(spec_runs))


def valid(answer):
    return isinstance(answer, dict) and isinstance(answer.get("criteria"), list)


def _level(a):
    return next((name for field, name in LEVELS if a.get(field) is not True), None)


def gaps(answer, crit):
    """The criteria the answer found short, each with the first failed level; ids the criteria lack are ignored."""
    by = {c["id"]: c for c in crit}
    found = []
    for a in answer.get("criteria") or []:
        if isinstance(a, dict) and a.get("id") in by and (lvl := _level(a)):
            found.append({**a, **by[a["id"]], "level": lvl})
    return found


def unanswered(answer, crit):
    seen = {a.get("id") for a in answer.get("criteria") or [] if isinstance(a, dict)}
    return [c["id"] for c in crit if c["id"] not in seen]


def gap_ticket(g, spec):
    """(title, body) of a gap's ticket: Where when file:line, the evidence, the criterion at all three levels as its
    acceptance criterion, and the original it relates to."""
    title = f"Gap in #{g['number']}: {clip(g['text'], 100).splitlines()[0]} ({g['level']})"
    where = str(g.get("where") or "").strip()
    body = ([f"Where: `{where}`", ""] if _WHERE.match(where) else []) + [
        f"Relates to #{g['number']}", "", "## Evidence", "",
        f"The convergence check of scope `{spec}` found criterion {g['id']} {g['level']}: "
        f"{str(g.get('evidence') or '').strip()}", "",
        "## Acceptance criteria", "", f"- [ ] {g['text']}: it exists, is not a stub and is called", "",
        "_From the agent-kit convergence check; check it, then label it ready._"]
    return title, "\n".join(body)


def duplicate(title, issues):
    """The number of an open ticket with a near-duplicate title, else None."""
    return similar_open(title, issues)
