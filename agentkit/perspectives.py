"""Specialist review perspectives (review.perspectives). Pure, no LLM.

A perspective is {name, paths, prompt, model}: when a changed file matches its paths, the review of that diff is
full and the matching perspectives run in place of the general review, each a lean call with its own focus."""
from pathlib import Path

from . import kb
from .config import DEFAULTS as CONFIG_DEFAULTS
from .llm import step_kind

OTHERS_MAX = 15  # findings per perspective that do not block, past which the rest are dropped (counted)
KIT_PROMPTS = Path(__file__).resolve().parent.parent / "prompts"
PREFIX = "review-"  # a perspective call's step kind: review-<name>
DEFAULTS = CONFIG_DEFAULTS["review"]["perspectives"]  # security, database, infra


def select(persp, changed, review_model):
    """The perspectives with a changed file in their paths: [{name, prompt, model, files}], in config order.
    model null = review_model (models.review). A perspective without paths never matches."""
    got = []
    for p in persp or []:
        files = [f for f in changed if p.get("paths") and kb.matches(f, p["paths"])]
        if files:
            got.append({"name": p["name"], "prompt": p.get("prompt") or p["name"],
                        "model": p.get("model") or review_model, "files": files})
    return got


def focus(prompt, root):
    """A perspective's focus text: a repo .md file (prompt ends with .md, relative to root) or a kit prompt
    prompts/perspective-<prompt>.md. ValueError when neither exists."""
    f = Path(root) / prompt if str(prompt).endswith(".md") else KIT_PROMPTS / f"perspective-{prompt}.md"
    if not f.is_file():
        raise ValueError(f"no perspective prompt {f}")
    return f.read_text()


def cap(findings, block_on, most=OTHERS_MAX, key="severity"):
    """(kept, dropped count): every finding whose `key` (severity) is in block_on, and at most `most` others, in order."""
    kept, others = [], 0
    for f in findings:
        if f.get(key) not in block_on:
            others += 1
            if others > most:
                continue
        kept.append(f)
    return kept, len(findings) - len(kept)


def merge(answers):
    """[(name, review answer)] -> one answer: findings tagged `perspective`, lessons and injection joined, criteria
    by text in first-seen order, met only when every perspective that judged it said met (evidence of the first
    that did not)."""
    crit, out = {}, {"findings": [], "lessons": [], "injection": []}
    for name, a in answers:
        out["findings"] += [{**f, "perspective": name} for f in a.get("findings") or []]
        out["lessons"] += a.get("lessons") or []
        out["injection"] += a.get("injection") or []
        for c in a.get("criteria") or []:
            had = crit.get(c["criterion"])
            if had is None or (had["met"] and not c["met"]):
                crit[c["criterion"]] = dict(c)
    return {"criteria": list(crit.values()), **out}


def valid(answer):
    """True when a perspective's answer has the review schema's lists (else it is not covered)."""
    return isinstance(answer, dict) and all(isinstance(answer.get(k), list) for k in ("criteria", "findings"))


def step(name):
    """The step (and cost row kind) of a perspective's review call."""
    return PREFIX + name


def is_call(row):
    """True for the cost row of a perspective's review call."""
    return step_kind(row).startswith(PREFIX)


def costs(calls):
    """{perspective name: usd} of the cost rows of perspective calls, in first-seen order."""
    by = {}
    for c in filter(is_call, calls):
        name = step_kind(c)[len(PREFIX):]
        by[name] = round(by.get(name, 0) + (c.get("usd") or 0), 4)
    return by


def tag(finding):
    """`[name] ` before a perspective's finding in the PR, else nothing."""
    return f"[{finding['perspective']}] " if finding.get("perspective") else ""


def pr_lines(review):
    """The PR's Automated review lines for one review: the perspectives that ran and those not covered."""
    ran = review.get("perspectives") or []
    missed = review.get("not_covered") or []
    lines = []
    if ran:
        lines.append("Perspectives: " + ", ".join(
            f"{p['name']} ({p['model']}" + (f"; {p['dropped']} findings past the cap dropped" if p.get("dropped") else "") + ")"
            for p in ran))
    if missed:
        lines.append("Not covered: " + ", ".join(f"{p['name']} ({p['reason']})" for p in missed))
    return lines


def log_lines(reviews):
    """`agent-kit log` lines: each round's perspectives, their findings, the not covered ones."""
    lines = []
    for i, rv in enumerate(reviews or [], 1):
        lines += [f"round {i}: {p['name']} {p['findings']} findings" + (f" ({p['dropped']} dropped)" if p.get("dropped") else "")
                  for p in rv.get("perspectives") or []]
        lines += [f"round {i}: {p['name']} not covered ({p['reason']})" for p in rv.get("not_covered") or []]
    return lines


def problems(persp, root):
    """What is wrong with review.perspectives (doctor): an entry that is not an object, has no name, a duplicate
    name, no paths, or a prompt that cannot be read."""
    if not isinstance(persp, list):
        return ["not a list"]
    found, seen = [], set()
    for i, p in enumerate(persp, 1):
        if not isinstance(p, dict):
            found.append(f"entry {i}: not an object")
            continue
        name = p.get("name")
        if not name:
            found.append(f"entry {i}: no name")
            continue
        if name in seen:
            found.append(f"{name}: named twice")
        seen.add(name)
        if not isinstance(p.get("paths"), list) or not p["paths"]:
            found.append(f"{name}: no paths, never runs")
        try:
            focus(p.get("prompt") or name, root)
        except ValueError as e:
            found.append(f"{name}: {e}")
    return found
