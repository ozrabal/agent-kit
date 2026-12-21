"""agent-kit audit: sweep the repo with the review perspectives and turn their findings into tickets. One lean,
read-only LLM call per perspective over the files in its paths; the findings become tickets with the refine label
(a human approves them before the loop takes them), duplicates of open tickets skipped."""
import re
import time

from . import kb, llm, perspectives, tracker as trackers
from .agentenv import agent_env
from .config import AUDIT_COST_LOG, AUDIT_LOG, runs_dir
from .untrusted import FIELD, INJECTION, reported
from .util import append_jsonl, log, one_line, out, plural, read_jsonl

PRIORITIES = ("P0", "P1", "P2", "P3")
ALWAYS = ("P0", "P1")  # kept past the cap
OTHERS_MAX = 15  # other findings per perspective, past which the rest are dropped (counted)
_WHERE = re.compile(r"^\S+:\d+$")

SCHEMA = {
    "type": "object",
    "properties": {
        "findings": {"type": "array", "items": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "priority": {"type": "string", "enum": list(PRIORITIES)},
                           "title": {"type": "string"}, "where": {"type": "string"}, "evidence": {"type": "string"},
                           "done_when": {"type": "string"}, "check": {"type": "string"}},
            "required": ["id", "priority", "title", "where", "evidence", "done_when", "check"]}},
        "unread": {"type": "array", "items": {"type": "string"}},
        "injection": FIELD,
    },
    "required": ["findings", "unread", "injection"],
}


def valid(answer):
    """True when an answer has the schema's findings and unread lists."""
    return isinstance(answer, dict) and all(isinstance(answer.get(k), list) for k in ("findings", "unread"))


def well_formed(f):
    """A finding a ticket can be made of: a priority, `where` as file:line, a title, evidence and done-when."""
    return (isinstance(f, dict) and f.get("priority") in PRIORITIES and bool(_WHERE.match(str(f.get("where") or "")))
            and all(str(f.get(k) or "").strip() for k in ("id", "title", "evidence", "done_when")))


def cap(findings, most=OTHERS_MAX):
    """(kept, dropped count): every P0/P1 finding and at most `most` others, in order."""
    return perspectives.cap(findings, ALWAYS, most, key="priority")


def where_file(f):
    return f["where"].rsplit(":", 1)[0]


def ticket(f, name):
    """(title, body) of a finding's ticket: Where and Priority first (backlog fields: `where`, priority 0-3), evidence,
    its done-when as the acceptance criterion, the Check line when it has one, and where it came from."""
    check = (f.get("check") or "").strip()
    body = [f"Where: `{f['where']}`", f"Priority: {f['priority'][1]}", "", "## Evidence", "", f["evidence"].strip(), "",
            "## Acceptance criteria", "", f"- [ ] {f['done_when'].strip()}", ""]
    if check:
        body += [f"Check: `{check}`", ""]
    body.append(f"_From agent-kit audit ({name}, {f['id']}); check it, then label it ready._")
    return f"{f['priority']}: {f['title'].strip()}", "\n".join(body)


def plain_title(title):
    """A title without a backlog id (`BL-3: `) and a priority (`P1: `) in front."""
    return re.sub(r"^(?:[A-Za-z][\w-]*-\d+:\s*)?(?:P[0-3]:\s*)?", "", title or "")


def names_path(text, path):
    """True when text names path as a whole path (not `data.py` for `a.py`, nor `a.py.bak`)."""
    return bool(re.search(r"(?<![\w./-])" + re.escape(path) + r"(?![\w/-]|\.\w)", text or ""))


def similar_open(title, issues, also=lambda i: True):
    """The number of an open ticket with a near-duplicate title (ids and priorities left out) for which also(issue)
    holds, else None. Shared with the convergence check's gap tickets."""
    title = plain_title(title)
    return next((n for n, i in issues.items() if i.get("state", "OPEN") == "OPEN" and also(i)
                 and kb.similar(plain_title(i.get("title")), title)), None)


def duplicate(f, issues):
    """The number of an open ticket that names the finding's file and has a near-duplicate title, else None."""
    path = where_file(f)
    return similar_open(f["title"], issues, lambda i: names_path(i.get("body"), path))


def _under(path, roots):
    return any(path == r.rstrip("/") or path.startswith(r.rstrip("/") + "/") for r in roots)


def scopes(persp, files, names, paths):
    """[{name, files}] per perspective (all, or the named ones in config order): the files in its paths, narrowed
    to the given paths (a file or a folder). ValueError on an unknown name."""
    known = [p["name"] for p in persp]
    unknown = [n for n in names if n not in known]
    if unknown:
        raise ValueError(f"no perspective {', '.join(unknown)} (review.perspectives: {', '.join(known)})")
    return [{"name": p["name"],
             "files": [f for f in files if p.get("paths") and kb.matches(f, p["paths"]) and (not paths or _under(f, paths))]}
            for p in persp if not names or p["name"] in names]


def system(focus):
    """The audit's instructions with a perspective's focus, as its system prompt."""
    from .loop import prompt  # loop imports much of the kit; only the run needs it
    return prompt("audit-system", focus=f"\n{focus.strip()}\n")


def user_text(name, files):
    return f"Perspective: {name}\nFiles in scope ({len(files)}):\n" + "\n".join(f"- {f}" for f in files)


def run(cfg, cwd, names=(), paths=(), dry=False, claude=None, tracker=None, files=None):
    """agent-kit audit: one lean read-only call per perspective with files in its paths; well-formed findings capped
    (cap), duplicates of open tickets (and of this audit's own) skipped, the rest created as tickets with the refine
    label, or printed with dry. A row per audit in runs/audit.jsonl. Returns (exit code, text to print): 1 when a
    perspective was not covered or a ticket could not be created."""
    persp = cfg["review"]["perspectives"]
    try:
        todo = scopes(persp, files if files is not None else out(["git", "ls-files"], cwd=cwd).splitlines(),
                    list(names), list(paths))
    except ValueError as e:
        return 2, str(e)
    runs = runs_dir(cfg)
    cost_log = runs / AUDIT_COST_LOG
    seen = len(read_jsonl(cost_log))
    tr = tracker or trackers.make(cfg)
    issues = dict(tr.issues())  # dry runs read them too: duplicates are skipped either way
    label = cfg["tracker"]["labels"]["refine"]
    call = claude or llm.bound(cfg)  # outside the try below: a bad runner.type is one config error
    lines, missed, made, dups, failed, unread = [], 0, [], 0, 0, {}
    for p in todo:
        name = p["name"]
        if not p["files"]:
            lines.append(f"{name}: no files in its paths, skipped")
            continue
        conf = next(x for x in persp if x["name"] == name)
        try:
            res, _ = call(
                user_text(name, p["files"]), cwd=cwd, step=f"audit:{name}", model=conf.get("model") or cfg["models"]["audit"],
                schema=SCHEMA, lean=True, system=system(perspectives.focus(conf.get("prompt") or name, cwd)),
                tools="Read,Grep,Glob", budget=cfg["budget_usd"]["audit"], cost_log=cost_log, env=agent_env(cfg))
        except (RuntimeError, ValueError) as e:
            missed += 1
            lines.append(f"{name}: not covered ({one_line(str(e))[:300]})")
            continue
        if not valid(res):
            missed += 1
            lines.append(f"{name}: not covered (no findings or unread in the answer)")
            continue
        if reported(res):
            missed += 1
            lines += [f"{name}: {INJECTION}, nothing created. Check the files it quotes:", *(f"- {x}" for x in reported(res))]
            continue
        good = [f for f in res["findings"] if well_formed(f)]
        bad = len(res["findings"]) - len(good)
        fresh, skipped = [], []
        for f in good:  # duplicates first, so they do not take the cap's slots
            d = duplicate(f, issues)
            (skipped.append((f, d)) if d is not None else fresh.append(f))
        kept, dropped = cap(fresh)
        lines.append(f"{name}: {plural(len(p['files']), 'file')}, {plural(len(res['findings']), 'finding')}"
                     + (f", {bad} malformed" if bad else "") + (f", {dropped} past the cap dropped" if dropped else ""))
        for f, d in skipped:
            lines.append(f"  skip {ticket(f, name)[0]}: duplicate of #{d}")
        for f in kept:
            title, body = ticket(f, name)
            d = duplicate(f, issues)  # one this audit just made
            if d is not None:
                skipped.append((f, d))
                lines.append(f"  skip {title}: duplicate of #{d}")
                continue
            if dry:
                n = f"new-{len(made) + 1}"
                lines += [f"  would create: {title} [{label}]", *("    " + l if l else "" for l in body.splitlines())]
            else:
                try:
                    n = tr.create_issue(title, body, [label])
                except RuntimeError as e:
                    failed += 1
                    lines.append(f"  create failed ({one_line(str(e))[:300]}): {title}")
                    continue
                lines.append(f"  created #{n}: {title} [{label}]")
            made.append(n)
            issues[n] = {"number": n, "title": title, "body": body, "state": "OPEN"}
        dups += len(skipped)
        if res["unread"]:
            unread[name] = res["unread"]
            lines.append(f"  unread: {', '.join(res['unread'])}")
    usd = round(sum(c.get("usd") or 0 for c in read_jsonl(cost_log)[seen:]), 4)
    append_jsonl(runs / AUDIT_LOG, {"ts": int(time.time()), "perspectives": [p["name"] for p in todo], "paths": list(paths),
                                    "dry_run": dry, "usd": usd, "created": 0 if dry else len(made), "duplicates": dups,
                                    "failed": failed, "not_covered": missed, "unread": unread})
    note = f"audit: LLM ${usd}, " + (f"{plural(len(made), 'ticket')} would be created" if dry else
                                     f"{plural(len(made), 'ticket')} created with {label}") + f", {plural(dups, 'duplicate')} skipped" + (f", {failed} failed" if failed else "")
    log(note)
    return (1 if missed or failed else 0), "\n".join([*lines, "", note])
