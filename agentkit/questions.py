"""Blocking questions (loop.questions, opt-in): the implementer may stop and ask; the human answers on the issue.
Pure functions; the loop (loop.py) calls the tracker and the LLM around them."""
import re

CHOICE = re.compile(r"\s*(\d{1,2})\s*[:.)-]?\s*([A-Za-z])(?![A-Za-z])\s*[,;]?")  # one leading `1A`, `2: c,`

ITEM = {"type": "object",
        "properties": {"question": {"type": "string"}, "options": {"type": "array", "items": {"type": "string"}},
                       "recommended": {"type": "string"}, "why": {"type": "string"}},
        "required": ["question", "options", "recommended", "why"]}


ROUND_MARKERS = ("<!-- agent-kit questions", "<!-- agent-kit plan")  # comments that ask, never answers


def marker(n, rnd):
    return f"<!-- agent-kit questions #{n} round {rnd} -->"


def letter(j):
    return chr(65 + j)


def index(ch):
    """The option index of a letter (`a` or `A` -> 0): the inverse of letter()."""
    return ord(ch.upper()) - 65


def recommended(q):
    """Index of the recommended option: `recommended` names it by letter (`a`, `B)`) or by its text; None if neither."""
    opts, rec = [o.strip() for o in q.get("options") or []], (q.get("recommended") or "").strip()
    if len(rec.rstrip(").")) == 1 and 0 <= (j := index(rec[0])) < len(opts):
        return j
    return next((j for j, o in enumerate(opts) if o.lower() == rec.lower()), None)


NEXT = "continues the same session with your answer"


def comment(key, n, rnd, items, head=None, mk=None, then=NEXT):
    """The issue comment that asks: numbered questions, options A/B/C with the recommended one marked. head: text
    before the questions (default: the decision line), mk: the round marker (plan.comment gives its own), then:
    what the next run does with the answer."""
    parts = [head or f"**{key}: the agent needs your decision before it goes on** (round {rnd})", ""]
    for i, q in enumerate(items, 1):
        rec, why = recommended(q), (q.get("why") or "").strip()
        parts += [f"### {i}. {q['question'].strip()}", ""]
        parts += [f"- **{letter(j)})** {o.strip()}" + (f" (recommended{': ' + why if why else ''})" if j == rec else "")
                  for j, o in enumerate(q.get("options") or [])]
        if rec is None and (q.get("recommended") or "").strip():
            parts += ["", f"Recommended: {q['recommended'].strip()}" + (f" ({why})" if why else "")]
        parts.append("")
    example = " ".join(f"{i}{letter(j)}" for i, q in enumerate(items, 1) if (j := recommended(q)) is not None) or "1A 2C"
    parts += [f"Answer in one comment on this issue, one letter per question (e.g. `{example}`); text after a choice "
              "or a free-text answer is passed on as written. "
              f"The next `agent-kit run` (or `run --wait` poll) {then}.",
              "", mk or marker(n, rnd)]
    return "\n".join(parts)


def answers(comments, n, rnd, trusted, kit_marker, mk=None):
    """Bodies of the comments that answer round rnd: posted after the questions comment (mk: its marker, a plan
    round's for plan.answers), by a trusted author association, not the kit's own nor another round's, not a bot,
    not empty. [] while unanswered (or the questions comment is gone)."""
    mk = mk or marker(n, rnd)
    at = max((i for i, x in enumerate(comments) if mk in (x.get("body") or "")), default=None)
    if at is None:
        return []
    return [x["body"].strip() for x in comments[at + 1:]
            if x.get("association") in trusted and (x.get("body") or "").strip()
            and kit_marker not in x["body"] and not any(m in x["body"] for m in ROUND_MARKERS)
            and not (x.get("author") or "").endswith("[bot]")]


def choices(items, reply):
    """The one-line choices a reply starts with (`1A 2C`, `1: a, 2) b and ...`): {question number: option index}.
    Reading stops at the first word that is not a choice, so numbers in free text are never taken for choices.
    Numbers or letters out of range are ignored."""
    got, at, reply = {}, 0, reply or ""
    while m := CHOICE.match(reply, at):
        i, j, at = int(m[1]), index(m[2]), m.end()
        if 1 <= i <= len(items) and 0 <= j < len(items[i - 1].get("options") or []):
            got.setdefault(i, j)
    return got


def overdue(asked, hours, now):
    """loop.questions.default_after_hours: the round was asked at least `hours` ago. Never when hours is unset or
    the round has no `ts` (every round the loop records has one)."""
    return bool(hours) and asked.get("ts") is not None and now - asked["ts"] >= hours * 3600


def default_reply(items):
    """The one-line answer that takes each question's recommended option; None when a question has none."""
    picks = [recommended(q) for q in items]
    return None if not picks or None in picks else " ".join(f"{i}{letter(j)}" for i, j in enumerate(picks, 1))


def default_round(asked, hours, now):
    """loop.questions.default_after_hours: {hours, reply} when the round is overdue and every question has a
    recommended option to take; None otherwise."""
    reply = overdue(asked, hours, now) and default_reply(asked.get("items") or [])
    return {"hours": hours, "reply": reply} if reply else None


def default_note(n, defaulted):
    """The run-log and PR Concerns line for a round that took the recommended options."""
    return f"No answer on issue #{n} after {defaulted['hours']}h: took the recommended options {defaulted['reply']}"


def qa(items, replies, defaulted=None):
    """The questions, the options chosen in one-line answers spelled out, and the human's answer as written
    (or, when nobody answered in time, that the recommended options were taken)."""
    qs = "\n".join(f"{i}. {q['question'].strip()} Options: "
                   + "; ".join(f"{letter(j)}) {o.strip()}" for j, o in enumerate(q.get("options") or []))
                   for i, q in enumerate(items, 1))
    picked = {}
    for r in replies:
        picked.update(choices(items, r))
    chosen = "".join(f"{i}. {items[i - 1]['question'].strip()} -> {letter(j)}) {items[i - 1]['options'][j].strip()}\n"
                     for i, j in sorted(picked.items()))
    return (f"## Your questions\n{qs}\n\n" + (f"## Chosen options\n{chosen}\n" if chosen else "")
            + (f"## No answer after {defaulted['hours']}h: the recommended options were taken\n" if defaulted
               else "## The human's answer\n") + "\n\n".join(replies))
