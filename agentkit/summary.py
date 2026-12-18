"""The Done / Not done / Needs you block, built from state.json only (no gh, no LLM). The same data feeds the end
of `agent-kit run`, `agent-kit status`, `report --json` ("summary"), the PR body's `## Status` and the needs-human
comments. Pure functions; the loop and the CLI read the states and print or post the result."""
from . import checks, report
from .config import FIXING_REVIEW, FOLLOWING, IMPLEMENTING
from .tracker import pr_number
from .util import brief, plural

BUCKETS = (("done", "Done"), ("not_done", "Not done"), ("needs_you", "Needs you"))
UNFINISHED = ("queued", IMPLEMENTING)  # also fixing_review<n>: the run stopped (or still runs) before its PR


def touched_since(state, since):
    """Whether the run's state changed at or after since (Run.set stamps `touched`); every run when since is None."""
    return since is None or (state.get("touched") or 0) >= since


def issue_url(state):
    """The issue's URL: recorded at pick, else derived from the PR URL; None when neither is known."""
    if state.get("url"):
        return state["url"]
    pr = state.get("pr") or ""
    return pr.rsplit("/pull/", 1)[0] + f"/issues/{state['number']}" if "/pull/" in pr else None


def gates_result(state):
    """none (no gate ran), green or failing: the last gates report."""
    g = state.get("gates") or {}
    return "none" if not g.get("results") else "green" if g.get("ok") else "failing"


def review_result(state):
    """(none|protected|skipped|passed|not_passed, last review, round count)."""
    reviews = state.get("reviews") or []
    rv = reviews[-1] if reviews else None
    kind = ("none" if not rv else "protected" if rv.get("protected") else "skipped" if rv.get("skipped")
            else "passed" if rv.get("pass") else "not_passed")
    return kind, rv, len(reviews)


GATES_SHORT = {"none": "no gates", "green": "gates green", "failing": "gates FAILING"}
REVIEW_SHORT = {"none": "no review", "protected": "review not run", "skipped": "review skipped",
                "passed": "review passed", "not_passed": "review not passed"}


def _pr_text(state, pr, extra=""):
    what = f"{GATES_SHORT[gates_result(state)]}, {REVIEW_SHORT[review_result(state)[0]]}" + extra
    return f"PR{f' #{pr_number(pr)}' if pr else ''} ({what})"


def entry(state):
    """One ticket: {number, key, bucket (done|not_done|needs_you), text, action, link, pr, touched}; None when the
    run has no record at all. text is the rendered item; action and link are set for needs_you (link: the comment
    that asks, else the PR, else the issue)."""
    n, st = state["number"], state.get("status")
    key, pr = state.get("key") or f"#{n}", state.get("pr")
    x = {"number": n, "key": key, "bucket": "not_done", "text": "", "action": None, "link": None, "pr": pr,
         "touched": state.get("touched")}

    def needs(action, link, on_issue=False):  # no comment URL: the issue for issue-side asks, else the PR
        x.update(bucket="needs_you", action=action,
                 link=link or (issue_url(state) if on_issue else None) or pr or issue_url(state))
        x["text"] = f"{key} {action}" + (f" ({x['link']})" if x["link"] else "")
        return x

    def not_done(why):
        x["text"] = f"{key} ({why})"
        return x

    if st == "done":
        x.update(bucket="done", text=f"{key} merged")
        return x
    if st == "pr_open":
        x.update(bucket="done", text=f"{key} {_pr_text(state, pr)}")
        return x
    if st in FOLLOWING:  # a fix on the open PR (running, or stopped inside it)
        x.update(bucket="done", text=f"{key} {_pr_text(state, pr, ', fixing ' + st[len(FIXING_REVIEW):])}")
        return x
    if st == "questions":
        q = (state.get("questions") or [{}])[-1]
        return needs(f"answer {plural(len(q.get('items') or []), 'question')}", q.get("url"), True)
    if st == "plan":
        p = (state.get("plans") or [{}])[-1]
        return needs(f"approve the plan (round {p.get('round') or 1})", p.get("url"), True)
    if st == "needs_human":
        nh, failure = state.get("needs_human") or {}, state.get("failure") or {}
        if failure and not nh:
            return needs(brief(failure.get("reason") or "draft PR"), pr)
        reason = nh.get("reason") or "needs a human"
        if reason.startswith("CI failed") and pr:
            return needs(f"CI failed {state.get('ci_rounds') or 1}x", f"{pr.rstrip('/')}/checks")
        return needs(brief(reason), nh.get("url"))
    if st == "failed":
        rep = state.get("failure_reported") or {}
        return needs(f"failed: {brief((state.get('failure') or {}).get('reason') or 'unknown')}", rep.get("url"), True)
    last = report.last_stale(state, ("stale", "waits")) if st in ("stale", "abandoned", None) else None
    if last:
        return not_done(f"{last['action']}: {brief(last['evidence'])}")
    if st == "abandoned":
        a = state.get("abandoned") or {}
        return not_done(f"abandoned: PR #{pr_number(a['pr'])} closed without merge" if a.get("pr") else "abandoned")
    if st in UNFINISHED or str(st).startswith(FIXING_REVIEW):
        return not_done(f"not finished: {st}")
    if st is not None:
        return not_done(st)
    rf = state.get("refine") or {}
    if rf.get("capped") and not (state.get("refine_apply") or {}).get("done"):
        return needs(f"refine stopped by a spend cap ({brief(rf['capped'], 80)})", rf.get("url"), True)
    if report.refine_waits(state):
        return needs(f"review the refine proposal (`agent-kit refine --apply {n}`)", rf.get("url"), True)
    note = report.refine_note(state)
    if note.startswith("not ready"):
        return not_done(note)
    if (state.get("parallel") or {}).get("error"):
        return not_done(f"setup failed: {brief(state['parallel']['error'], 80)}")
    if len(state) > 1:  # touched: a refine check, a scope record ... but never started
        return not_done("not started")
    return None


def build(states):
    """{"done": [...], "not_done": [...], "needs_you": [...]}: one entry per run with a record, in ticket-number
    order."""
    out = {b: [] for b, _ in BUCKETS}
    for s in sorted(states, key=lambda s: s["number"]):
        e = entry(s)
        if e:
            out[e["bucket"]].append(e)
    return out


def for_status(states, since):
    """`agent-kit status`: runs touched since the last `run` started (since), plus every Needs you and every
    Not done of a run that started (a status-less one, e.g. refine not ready, shows in the ticket lines above)."""
    by = {s["number"]: s for s in states}
    keep = lambda e: (touched_since(by[e["number"]], since) or e["bucket"] == "needs_you"
                      or (e["bucket"] == "not_done" and by[e["number"]].get("status") is not None))
    return {b: [e for e in items if keep(e)] for b, items in build(states).items()}


def render(block):
    """The block as up to three lines ("Done: ...", "Not done: ...", "Needs you: ..."), empty buckets left out."""
    lines = [f"{head}: " + ", ".join(e["text"] for e in block[b]) for b, head in BUCKETS if block[b]]
    return "\n".join(lines) or "no tickets touched"


def _verified(state, cfg):
    """(done, not_verified) phrases for one ticket's PR: what the gates, the review and the red/green check proved."""
    done, gaps = [], []
    g, gr = state.get("gates") or {}, gates_result(state)
    if gr == "none":
        gaps.append("gates not run" if cfg.get("gates") else "no gates configured")
    elif gr == "green":
        done.append(f"gates green ({', '.join(r['name'] for r in g['results'])})")
    else:
        gaps.append(f"gates failing ({', '.join(r['name'] for r in g['results'] if not r['ok'])})")
    kind, rv, rounds = review_result(state)
    if kind == "none":
        gaps.append("no automated review")
    elif kind == "protected":
        gaps.append("review not run (protected files changed)")
    elif kind == "skipped":
        gaps.append(f"review skipped ({rv['skipped']})")
    elif kind == "passed":
        done.append(f"review passed ({plural(rounds, 'round')})")
    else:
        gaps.append(f"review not passed after {plural(rounds, 'round')}")
    t = state.get("tdd")
    if not t:
        gaps.append("tests: red/green check " + ("not run" if cfg["loop"]["tdd"]["enabled"] else "off (loop.tdd)"))
    elif t.get("status") == "red":
        done.append("tests red on base -> green")
    else:
        gaps.append(f"tests: {t.get('reason') or t.get('status')}")
    rows = checks.last(state.get("checks"))
    if rows and not checks.unproven(rows):
        done.append(f"checks proven ({len(rows)} of {len(rows)})")
    gaps += [f"check `{r['cmd']}` not proven: {r['reason']}" for r in checks.unproven(rows)]
    if kind in ("passed", "not_passed"):
        unmet = sum(1 for c in rv.get("criteria") or [] if not c.get("met"))
        left = [f for f in rv.get("findings") or [] if f.get("severity") not in cfg["review"]["block_on"]]
        unproven = report.unproven(left)
        if unmet:
            gaps.append(f"{unmet} acceptance criteri{'on' if unmet == 1 else 'a'} unmet")
        if len(left) > unproven:
            gaps.append(f"{plural(len(left) - unproven, 'minor finding')} left")
        if unproven:
            gaps.append(f"{plural(unproven, 'unproven finding')} ({report.UNPROVEN})")
        disputed = len(report.disputed_all(state.get("reviews")))
        if disputed:
            gaps.append(f"{plural(disputed, 'disputed finding')} (refuted by the verifier: check {'it' if disputed == 1 else 'them'})")
    return done, gaps


def ticket_md(state, cfg):
    """The PR body's `## Status` (and the needs-human comments): Done / Not verified / Needs you for one ticket."""
    done, gaps = _verified(state, cfg)
    e = entry(state) or {}
    if e.get("bucket") == "needs_you":
        you = e["action"] + (f" ({e['link']})" if e.get("link") else "")
    elif cfg["merge"]["policy"] == "auto":
        you = "nothing (merge.policy auto merges it when CI is green)"
    else:
        you = "review and merge"
    return (f"## Status\n\n- Done: {'; '.join(done) or 'nothing'}\n- Not verified: {'; '.join(gaps) or 'nothing'}\n"
            f"- Needs you: {you}\n")


def with_status(body, md):
    """body with its `## Status` section replaced by md (up to the next level-2 heading); a body without one
    (a PR opened before the section existed) gets md after its first paragraph ("Closes #n")."""
    head = "## Status\n"
    if body.startswith(head) or f"\n{head}" in body:
        i = 0 if body.startswith(head) else body.index(f"\n{head}") + 1
        j = body.find("\n## ", i + len(head))
        return body[:i] + md.rstrip("\n") + ("\n" + body[j:] if j >= 0 else "\n")
    first, sep, rest = body.partition("\n\n")
    return f"{first}\n\n{md.rstrip()}\n\n{rest}" if sep else f"{body.rstrip()}\n\n{md}"
