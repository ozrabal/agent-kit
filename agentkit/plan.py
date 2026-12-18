"""Plan-first for large tickets (loop.plan_first): the ticket size, the plan comment and its approval. Pure
functions; the loop (loop.py, the plan stage) calls the tracker and the LLM around them."""
import re

from . import questions, refine, stale
from .untrusted import FIELD

SIZES = ("S", "M", "L")
SCHEMA = {"type": "object", "properties": {"plan": {"type": "string"}, "injection": FIELD},
          "required": ["plan", "injection"]}
TOOLS = "Read,Grep,Glob"  # the plan session reads, it changes nothing
ITEMS = [{"question": "Approve this plan?", "options": ["Approve: implement it as planned",
                                                     "Change it: write what to change after the letter"],
          "recommended": "A", "why": ""}]

_LABEL = re.compile(r"^size\s*[:=/-]?\s*([sml])$", re.I)
_LINE = re.compile(r"^[\s>*-]*(?:\*\*|__)?size:?(?:\*\*|__)?:?\s*(?:\*\*|__)?([sml])\b", re.I)


def size(labels, body, lc, heading="acceptance criteria"):
    """(S|M|L, source): a `size:L` label, else a `Size: L` line outside code fences, else the script estimate
    (lc = cfg["loop"], heading = refine.criteria_heading; thresholds in lc["size"]: L when any L threshold is reached, M likewise, else S)."""
    for lab in labels or []:
        if m := _LABEL.match(lab.strip()):
            return m[1].upper(), "label"
    for line in stale.unfenced(body or "").splitlines():
        if m := _LINE.match(line):
            return m[1].upper(), "line"
    got = {"criteria": len(refine.criteria(body, heading) or []), "chars": len(body or ""),
           "paths": len(stale.named(body or ""))}
    for s in ("L", "M"):
        if any(got[k] >= v for k, v in lc["size"][s].items() if v):
            return s, "estimate"
    return "S", "estimate"


def needs(lc, sz):
    """The ticket of this size gets a plan first (loop.plan_first)."""
    return sz in (lc.get("plan_first") or [])


def marker(n, rnd):
    """The plan round's marker: its own, so plan and question rounds never answer each other."""
    return f"<!-- agent-kit plan #{n} round {rnd} -->"


def answers(comments, n, rnd, trusted, kit_marker):
    """Trusted replies to plan round rnd (questions.answers with the plan marker)."""
    return questions.answers(comments, n, rnd, trusted, kit_marker, mk=marker(n, rnd))


def comment(key, n, rnd, text):
    """The issue comment with the plan and the approve/change question (a questions round: the same marker, so
    questions.answers reads the reply)."""
    head = f"**{key}: plan for approval before implementing** (round {rnd})\n\n{text.strip()}\n\n---"
    return questions.comment(key, n, rnd, ITEMS, head=head, mk=marker(n, rnd),
                             then="implements the approved plan or plans again")


def posted(comments, n, rnd):
    """The plan text of round rnd's comment when it is already on the issue (a run that died after posting it),
    else None."""
    mk = marker(n, rnd)
    body = next((c.get("body") or "" for c in reversed(comments or []) if mk in (c.get("body") or "")), None)
    return body.split("\n\n", 1)[1].split("\n\n---", 1)[0].strip() if body and "\n\n---" in body else None


def verdict(replies):
    """("approve" | "change", the text after the choice). A reply that starts with 1A approves; anything else (1B,
    free text) asks for a new plan with the text as feedback. Several replies: the first choice counts, texts join."""
    decision, texts = None, []
    for r in replies or []:
        m = questions.CHOICE.match(r or "")
        got = m and questions.choices(ITEMS, m[0])
        if got and decision is None:
            decision = "approve" if got[1] == 0 else "change"
        texts.append((r[m.end():] if got else r).strip())
    return decision or "change", "\n\n".join(t for t in texts if t)
