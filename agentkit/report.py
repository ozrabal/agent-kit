"""Per-ticket cost, tokens and rounds from .agent/runs/<n>/ (state.json + cost.jsonl). No LLM.
Used by `agent-kit report` and the sandbox benchmark to compare runs."""
import time
from pathlib import Path

from . import hooks as hook_log
from . import checks, inbox, kbhome, perspectives, spend, stages
from .followup import poll_text
from .llm import step_kind
from .config import AUDIT_LOG, DEFAULTS, RETRIES_LOG, RETRO_LOG
from .util import one_line, plural, read_json, read_jsonl

TOKENS = ("in", "cache_r", "out")
HOOKS = ("hook_calls", "edit_blocks", "stop_blocks", "guard_blocks", "gates_blocks", "repeat_blocks", "hook_errors")  # gates: in-session `agent-kit gates`
REVIEWS = ("review_skipped", "review_light", "review_full", "review_usd", "review_in", "review_cache_r",
           "review_unproven",  # unproven: blocking findings downgraded for lack of file:line or evidence (loop.prove)
           "verify_confirmed", "verify_refuted", "verify_usd",  # the verifier of blocking findings (loop._verify)
           "perspective_calls", "perspective_usd")  # specialist reviews (review.perspectives), step review-<name>
FOLLOW = ("polls", "triaged", "triage_fixes", "triage_usd", "comment_fixes", "ci_fixes", "needs_human")  # after the PR is open
REFINE = ("refine_checks", "refine_failed", "refine_proposed", "refine_usd", "refine_applied", "split_created")
PLAN = ("plan_calls", "plan_usd", "plan_rounds")  # plan-first (loop.plan_first): plan calls, their cost, rounds posted
CONVERGE = ("converge_usd", "converge_gaps")  # the convergence check of a finished scope (loop.converge), on its last merged run
PARALLEL = ("parallel", "lock_stale", "lock_busy")  # ran in a batch; stale locks removed; skipped as locked
CHECKS = ("checks", "checks_failed")  # ticket `Check:` commands in the last round; not proven (or refused)
STALE = ("stale", "stale_waits")  # triage before implement (loop.triage): found stale; waited on an overlapping PR
UNPROVEN = "no file:line or evidence"  # why loop.prove downgraded a blocking review finding to minor
MONEY = ("usd", "review_usd", "verify_usd", "perspective_usd", "triage_usd", "refine_usd", "plan_usd", "converge_usd")  # shown with two decimals
METRICS = ("usd", "calls", "capped", "fix_rounds", "review_rounds", "escalated", "injection", *REVIEWS, *FOLLOW, *REFINE, *PLAN, *CONVERGE, *PARALLEL, *STALE, *CHECKS,
           *HOOKS, *TOKENS)  # summed in "total", compared by the benchmark


def _gates(state):
    rep = state.get("gates")
    return "-" if not rep else ("pass" if rep.get("ok") else "FAIL")


def hook_counts(rows, state):
    """The ticket run's hook log rows (.agent/runs/hooks.jsonl), counted."""
    mine = hook_log.rows_for(rows, state)
    def n(event, outcome):
        return sum(1 for r in mine if (event is None or r.get("event") == event) and r.get("outcome") == outcome)
    return {"hook_calls": len(mine), "edit_blocks": n("post-edit", hook_log.BLOCK),
            "stop_blocks": n("stop", hook_log.BLOCK), "guard_blocks": n("guard", hook_log.BLOCK),
            "gates_blocks": n("gates", hook_log.BLOCK), "repeat_blocks": n("repeat", hook_log.BLOCK),
            "hook_errors": n(None, hook_log.ERROR)}


def finding_at(f):
    """A review finding's file:line (only the file when it gave no line)."""
    return (f.get("file") or "-") + (f":{f['line']}" if f.get("line") else "")


def unproven(findings):
    """How many review findings loop.prove downgraded (`unproven`: no file:line or evidence)."""
    return sum(1 for f in findings or [] if f.get("unproven"))


CONFIRMED, REFUTED, UNDECIDED = "CONFIRMED", "REFUTED", "UNDECIDED"  # the verifier's verdicts (loop.VERIFY_SCHEMA)
UNVERIFIED = "UNVERIFIED"  # the loop's: not checked (review.verify_max, a failed call, a spend cap, a bad answer)
VERDICTS = (CONFIRMED, REFUTED, UNDECIDED, UNVERIFIED)


def verdict_counts(findings):
    """{verdict: how many findings got it} for every verdict in VERDICTS (loop._verify)."""
    got = [(f.get("verify") or {}).get("verdict") for f in findings or []]
    return {v: got.count(v) for v in VERDICTS}


def disputed(findings):
    """The review findings the verifier refuted (loop._verify): they do not fail a round."""
    return [f for f in findings or [] if (f.get("verify") or {}).get("verdict") == REFUTED]


def disputed_all(reviews):
    """The refuted findings of every review round; a finding (file:line and issue) reported again counts with its
    last verdict."""
    last = {}
    for rv in reviews or []:
        for f in rv.get("findings") or []:
            if f.get("verify"):
                last[(finding_at(f), f.get("issue"))] = f
    return disputed(last.values())


def disputed_md(findings):
    """The refuted findings as a list for the PR body and the needs-human details; "" when none."""
    fs = disputed(findings)
    return "\n".join(["Disputed (refuted by the verifier, not fixed: check them):"] + [
        f"- [{f['severity']}] `{finding_at(f)}`: {f['issue']} ({f['verify']['reason']}: {f['verify'].get('note') or '-'})"
        for f in fs]) if fs else ""


def blocking(findings, block_on):
    """The findings that fail a round: severity in block_on, not refuted by the verifier."""
    return [f for f in findings or [] if f.get("severity") in block_on and (f.get("verify") or {}).get("verdict") != REFUTED]


def review_counts(state, calls):
    """Review decisions (the plan on each state.json review) by tier, what the review calls cost, and the findings
    downgraded as unproven."""
    tiers = [rv["plan"].get("tier") for rv in state.get("reviews") or [] if rv.get("plan")]
    rv = [c for c in calls if step_kind(c) == "review"]
    verdicts = verdict_counts([f for r in state.get("reviews") or [] for f in r.get("findings") or []])
    return {"review_skipped": tiers.count("skip"), "review_light": tiers.count("light"),
            "review_full": tiers.count("full"), "review_usd": round(sum(c.get("usd") or 0 for c in rv), 4),
            "review_in": sum(c.get("in") or 0 for c in rv), "review_cache_r": sum(c.get("cache_r") or 0 for c in rv),
            "review_unproven": sum(unproven(r.get("findings")) for r in state.get("reviews") or []),
            "verify_confirmed": verdicts[CONFIRMED], "verify_refuted": verdicts[REFUTED],
            "verify_usd": round(sum(c.get("usd") or 0 for c in calls if step_kind(c) == "verify"), 4),
            **_perspective_counts(calls)}


def _perspective_counts(calls):
    by = perspectives.costs(calls)
    return {"perspective_calls": sum(1 for c in calls if perspectives.is_call(c)),
            "perspective_usd": round(sum(by.values()), 4), "perspectives": by}


def follow_counts(state, calls):
    """PR follow-up: polls, triaged comments and their cost, comment and CI fix rounds, needs a human."""
    steps = [step_kind(c) for c in calls]
    return {"polls": state.get("poll_count") or len(state.get("polls") or []), "triaged": len(state.get("triage") or []),
            "triage_fixes": sum(1 for t in state.get("triage") or [] if t.get("action") == "fix"),
            "triage_usd": round(sum(c.get("usd") or 0 for c in calls if step_kind(c) == "triage"), 4),
            "comment_fixes": steps.count("fix-comments"), "ci_fixes": steps.count("fix-ci"),
            "needs_human": 1 if state.get("needs_human") else 0}


def refine_counts(state, calls):
    """The refine step: checks made, the last one failing, a proposal posted, its cost, applied, split issues made."""
    rf, ap = state.get("refine") or {}, state.get("refine_apply") or {}
    return {"refine_checks": state.get("refine_checks") or 0, "refine_failed": 1 if rf and not rf.get("ok") else 0,
            "refine_proposed": 1 if rf.get("proposed") else 0,
            "refine_usd": round(sum(c.get("usd") or 0 for c in calls if step_kind(c) == "refine"), 4),
            "refine_applied": 1 if ap.get("done") else 0, "split_created": len(ap.get("created") or [])}


def plan_counts(state, calls):
    """Plan-first: the plan calls (steps plan, plan:2, ...), their cost and the rounds posted on the issue."""
    pl = [c for c in calls if step_kind(c) == "plan"]
    return {"plan_calls": len(pl), "plan_usd": round(sum(c.get("usd") or 0 for c in pl), 4),
            "plan_rounds": state.get("plan_rounds") or 0}


def converge_counts(state, calls):
    """The convergence check charged to this run: its cost and the gaps it found."""
    return {"converge_usd": round(sum(c.get("usd") or 0 for c in calls if step_kind(c) == "converge"), 4),
            "converge_gaps": (state.get("converge") or {}).get("gaps") or 0}


def converge_lines(cv):
    """`agent-kit log` lines for the convergence check charged to this run (Loop._converge)."""
    if not cv:
        return []
    head = f"scope {cv.get('scope')}: {', '.join('#%d' % n for n in cv.get('tickets') or [])}"
    if cv.get("error"):
        return ["## converge", head, f"failed: {one_line(cv['error'])[:300]}"]
    if cv.get("injection"):
        return ["## converge", head, "possible prompt injection, nothing created"]
    made = ", ".join(f"#{n}" for n in cv.get("created") or []) or "none"
    return ["## converge", head, f"{cv.get('criteria') or 0} criteria, {cv.get('gaps') or 0} gaps, created {made}"
            + (f", {len(cv['duplicates'])} duplicates" if cv.get("duplicates") else "")]


def check_counts(state):
    """Ticket checks of the last round (checks.last): how many, how many did not prove the change."""
    rows = checks.last(state.get("checks"))
    return {"checks": len(rows), "checks_failed": len(checks.unproven(rows))}


def parallel_counts(state):
    events = [x.get("event") for x in state.get("locks") or []]
    batch = (state.get("parallel") or {}).get("batch") or []
    return {"parallel": 1 if len(batch) > 1 else 0, "lock_stale": events.count("stale"),
            "lock_busy": events.count("busy")}


def stale_counts(state):
    acts = [x.get("action") for x in state.get("stale") or []]
    return {"stale": 1 if "stale" in acts else 0, "stale_waits": acts.count("waits")}


def run_dirs(runs_dir):
    """The run folders (.agent/runs/<number>) in ticket-number order."""
    d = Path(runs_dir)
    return sorted((p for p in d.iterdir() if p.is_dir() and p.name.isdigit()), key=lambda p: int(p.name)) if d.is_dir() else []


def newer(rows, since):
    """Rows (cost, hook log) at or after since (unix ts); all of them when since is None."""
    return [r for r in rows if since is None or (r.get("ts") or 0) >= since]


STAMPED_LISTS = ("gate_failures", "reviews", "tdd_checks", "escalations", "triage", "follow_ups", "polls", "locks",
                 "overrides", "stale", "injection", "checks", "stages")  # state.json lists whose entries carry a ts
STAMPED_LAST = ("failure", "failure_reported", "needs_human", "refine", "refine_apply", "parallel", "cap", "lessons", "converge")  # one dict with a ts, the last recorded


def since_state(state, since):
    """state with its stamped entries cut to those recorded at or after since: STAMPED_LISTS keep newer entries,
    STAMPED_LAST dicts are dropped when older; entries without ts (recorded before ts was) count as older. The
    counters follow: poll_count = newer polls kept, refine_checks = 1 when the last check is newer. The latest
    status, gates and tdd results (no ts) stay as they are. Unchanged for None."""
    if since is None:
        return state
    cut = {k: newer(state.get(k) or [], since) for k in STAMPED_LISTS}
    cut.update({k: state[k] if state.get(k) and (state[k].get("ts") or 0) >= since else None for k in STAMPED_LAST})
    return {**state, **cut, "poll_count": len(cut["polls"]), "refine_checks": 1 if cut["refine"] else 0}


def _stamped_since(state):
    """since_state(...) kept a stamped entry: the run did something in the window, with or without a call."""
    return any(state.get(k) for k in (*STAMPED_LISTS, *STAMPED_LAST))


def collect(runs_dir, since=None):
    """{"rows": [one per ticket run], "total": sums}. since: unix ts; older calls and state entries are
    ignored (since_state) and runs with no newer call and no newer stamped state entry are left out."""
    rows = []
    runs_dir = Path(runs_dir)
    hook_rows = newer(read_jsonl(runs_dir / hook_log.LOG_NAME), since)
    for d in run_dirs(runs_dir):
        calls = newer(read_jsonl(d / "cost.jsonl"), since)
        state = since_state(read_json(d / "state.json", {}) or {}, since)
        if since is not None and not calls and not _stamped_since(state):
            continue  # nothing recorded since: no call and no stamped entry (a stale triage makes no call)
        steps = [step_kind(c) for c in calls]
        row = {
            "ticket": int(d.name), "key": state.get("key") or f"#{d.name}", "title": state.get("title") or "",
            "status": state.get("status") or "-", "usd": round(sum(c.get("usd") or 0 for c in calls), 4),
            "calls": len(calls), "fix_rounds": steps.count("fix-gates"), "review_rounds": steps.count("review") + sum(
                1 for rv in state.get("reviews") or [] if rv.get("perspectives")),  # a perspective round: no "review" call
            "gates": _gates(state), "tdd": (state.get("tdd") or {}).get("status") or "-",
            "escalated": len(state.get("escalations") or []), "capped": 1 if state.get("cap") else 0,
            "injection": len(state.get("injection") or []),  # reports of external text that tried to instruct a model
        }
        row.update(review_counts(state, calls))
        row.update(follow_counts(state, calls))
        row.update(refine_counts(state, calls))
        row.update(plan_counts(state, calls))
        row.update(converge_counts(state, calls))
        row.update(parallel_counts(state))
        row.update(stale_counts(state))
        row.update(check_counts(state))
        row.update(hook_counts(hook_rows, state))
        row.update({t: sum(c.get(t) or 0 for c in calls) for t in TOKENS})
        rows.append(row)
    total = {k: round(sum(r.get(k) or 0 for r in rows), 4) for k in METRICS}
    by = {}
    for r in rows:
        for name, usd in r["perspectives"].items():
            by[name] = round(by.get(name, 0) + usd, 4)
    return {"rows": rows, "total": total, "perspectives": by}


COLUMNS = [("ticket", "key"), ("status", "status"), ("usd", "usd"), ("capped", "capped"), ("calls", "calls"), ("fix", "fix_rounds"),
           ("review", "review_rounds"), ("escal", "escalated"), ("inject", "injection"), ("rv_skip", "review_skipped"), ("rv_light", "review_light"),
           ("rv_full", "review_full"), ("rv_usd", "review_usd"), ("rv_in", "review_in"),
           ("rv_cache_r", "review_cache_r"), ("rv_unprov", "review_unproven"), ("vf_conf", "verify_confirmed"),
           ("vf_ref", "verify_refuted"), ("vf_usd", "verify_usd"), ("rv_p", "perspective_calls"), ("rv_p_usd", "perspective_usd"), ("polls", "polls"), ("triaged", "triaged"), ("tr_fix", "triage_fixes"), ("tr_usd", "triage_usd"),
           ("cm_fix", "comment_fixes"), ("ci_fix", "ci_fixes"), ("human", "needs_human"), ("rf_chk", "refine_checks"), ("rf_fail", "refine_failed"),
           ("rf_prop", "refine_proposed"), ("rf_usd", "refine_usd"), ("rf_appl", "refine_applied"), ("rf_split", "split_created"),
           ("pl_calls", "plan_calls"), ("pl_usd", "plan_usd"), ("pl_rnd", "plan_rounds"),
           ("cv_usd", "converge_usd"), ("cv_gaps", "converge_gaps"),
           ("par", "parallel"), ("lk_stale", "lock_stale"), ("lk_busy", "lock_busy"), ("stale", "stale"), ("st_wait", "stale_waits"), ("gates", "gates"), ("tdd", "tdd"),
           ("chk", "checks"), ("chk_fail", "checks_failed"), ("hooks", "hook_calls"), ("edit_blk", "edit_blocks"), ("stop_blk", "stop_blocks"), ("guard_blk", "guard_blocks"), ("gates_blk", "gates_blocks"), ("repeat_blk", "repeat_blocks"), ("hook_err", "hook_errors"), *((t, t) for t in TOKENS)]


def retro_line(runs_dir):
    """`agent-kit report` footer from .agent/runs/retro.jsonl (one row per `agent-kit retro`); "" before the first."""
    rows = read_jsonl(Path(runs_dir) / RETRO_LOG)
    if not rows:
        return ""
    last = rows[-1]
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(last.get("ts") or 0))
    return (f"retro: {plural(len(rows), 'run')}, LLM ${sum(r.get('usd') or 0 for r in rows):.2f}, "
            f"{sum(len(r.get('rules') or []) for r in rows)} rules and {sum(r.get('gotchas') or 0 for r in rows)} "
            f"gotchas proposed; last {when} ({last.get('mode')}: {len(last.get('rules') or [])} rules, "
            f"{last.get('gotchas') or 0} gotchas, {last.get('config') or 0} config)")


def audit_line(runs_dir):
    """`agent-kit report` footer from .agent/runs/audit.jsonl (one row per `agent-kit audit`); "" before the first."""
    rows = read_jsonl(Path(runs_dir) / AUDIT_LOG)
    if not rows:
        return ""
    last = rows[-1]
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(last.get("ts") or 0))
    notes = [x for x in ("dry run" if last.get("dry_run") else "",
                         f"{last['not_covered']} not covered" if last.get("not_covered") else "") if x]
    return (f"audit: {plural(len(rows), 'run')}, LLM ${sum(r.get('usd') or 0 for r in rows):.2f}, "
            f"{plural(sum(r.get('created') or 0 for r in rows), 'ticket')} created, "
            f"{plural(sum(r.get('duplicates') or 0 for r in rows), 'duplicate')} skipped; last {when}"
            + (f" ({', '.join(notes)})" if notes else ""))


def inbox_line(cfg, now=None):
    """`agent-kit report` footer: learned lessons waiting in the inbox of the main checkout ("" when none)."""
    o = inbox.overview(cfg, cfg["_root"], now)
    if not o["count"]:
        return ""
    return f"lessons: {o['count']} waiting in {cfg['kb']['dir']}/inbox/ ({inbox.oldest_text(o)}): `agent-kit kb inbox`"


def kb_line(cfg, now=None):
    """`agent-kit report` footer: the index home's last refresh and merged tickets not yet published ("" before
    the first refresh)."""
    o = kbhome.overview(cfg)
    r = o["last_refresh"]
    if not r and not o["unpublished"]:
        return ""
    if not r:
        head = "never refreshed"
    elif r.get("error"):
        head = f"last refresh FAILED: {r['error'][:120]}"
    else:
        head = f"refreshed {ago(r['ts'], now)} at {r.get('head', '?')}"
    every = cfg["kb"]["publish_every"]
    tail = f"; {plural(o['unpublished'], 'merged ticket')} not published" if o["unpublished"] else ""
    notes = [f"publish_every {every}" if every and every > 0 else "", f"last PR {o['pr']}" if o["pr"] else ""]
    notes = "; ".join(x for x in notes if x)
    return (f"kb index: {head}{tail}" + (f" ({notes})" if tail and notes else "")
            + (": `agent-kit kb publish`" if tail else ""))


def ago(ts, now=None):
    """3h ago, 2d ago, 5m ago."""
    secs = max(0, int((time.time() if now is None else now) - ts))
    return f"{secs // 86400}d ago" if secs >= 86400 else f"{secs // 3600}h ago" if secs >= 3600 else f"{secs // 60}m ago"


def inbox_count(cfg):
    """`agent-kit report --json` key `inbox`: lessons waiting in the main checkout's inbox."""
    return inbox.overview(cfg, cfg["_root"])["count"]


def retries(runs_dir, since=None):
    """Rows of .agent/runs/retries.jsonl at or after since: {"retried", "gave_up" (count), "last_gave_up" (row)}."""
    rows = [r for r in read_jsonl(Path(runs_dir) / RETRIES_LOG) if since is None or (r.get("ts") or 0) >= since]
    gave = [r for r in rows if r.get("action") == "gave_up"]
    return {"retried": len(rows) - len(gave), "gave_up": len(gave), "last_gave_up": gave[-1] if gave else None}


def retries_line(runs_dir, since=None):
    """`agent-kit report` footer: gh errors `run --wait` retried and gave up on; "" when none."""
    n = retries(runs_dir, since)
    return f"gh retries in run --wait: {n['retried']}, gave up {n['gave_up']}" if n["retried"] or n["gave_up"] else ""


def caps_line(rep, cfg):
    """`agent-kit report` footer: the caps in effect, the costliest ticket and how many a cap stopped."""
    b, rows, usd = cfg["budget_usd"], rep["rows"], spend.usd
    top = max(rows, key=lambda r: r["usd"], default=None)
    return (f"caps: ticket_max {usd(b['ticket_max'])}" + (f" (highest {top['key']} {usd(top['usd'])})" if top else "")
            + f", run_max {usd(b['run_max'])}; {plural(int(rep['total'].get('capped') or 0), 'ticket')} stopped by a cap")


def spend_lines(state, cost_log, cfg):
    """`agent-kit log`: the ticket's spend against budget_usd.ticket_max and its gate-fix rounds against
    loop.max_fix_rounds_ticket (both since your last override), and the cap it hit."""
    most, base = cfg["budget_usd"]["ticket_max"], spend.override_baseline(state)
    used = spend.ticket_spent(cost_log, base["since"])
    head = (f"${used:.2f} of budget_usd.ticket_max {spend.usd(most)} ({round(100 * used / most)}%)" if most
            else f"${used:.2f}, no budget_usd.ticket_max")
    rounds = (state.get("fix_rounds") or 0) - base["fix_rounds"]
    lines = ["## spend", f"{head}{' since your override' if base['since'] is not None else ''}; gate-fix rounds "
                         f"{rounds} of loop.max_fix_rounds_ticket {cfg['loop']['max_fix_rounds_ticket']}"]
    cap = state.get("cap")
    if cap and cap.get("spent") is not None:
        lines.append(f"{cap['step']}: {spend.cap_text(cap)}")
    return lines


def failure_reported_text(state, labels):
    """Whether a failed run (no PR) was reported on its issue (Loop._report_failure); labels = tracker.labels."""
    rep = state.get("failure_reported") or {}
    if rep.get("skipped"):
        return f"not reported ({rep['skipped']})"
    if rep:
        return f"labelled {labels['needs_human']}, reason posted on the issue"
    return f"not reported yet (the next reconcile labels {labels['needs_human']} and comments)"


def run_lines(state, labels=None):
    """`agent-kit log` lines for a run's scope, failure, red/green checks, escalated fix rounds, follow-up, refine,
    parallel. labels: tracker.labels (default labels when not given)."""
    lines = ["## scope", state["scope"]] if state.get("scope") else []
    lines += converge_lines(state.get("converge"))
    if state.get("status") == "failed" and state.get("failure"):
        lines += ["## failure", one_line(state["failure"].get("reason"))[:300],
                  failure_reported_text(state, labels or DEFAULTS["tracker"]["labels"])]
    if state.get("injection"):  # Loop._injected: the run stopped there
        lines.append("## injection")
        lines += [f"{x['step']}: {item}" for x in state["injection"] for item in x["items"]]
    if state.get("tdd_checks"):
        lines.append("## tdd")
        lines += [f"{i}. {t['status'].upper()}{' gate ' + t['gate'] if t.get('gate') else ''}, {t['secs']}s: "
                  f"{t['reason']}" + (f" ({', '.join(t['files'])})" if t.get("files") else "")
                  for i, t in enumerate(state["tdd_checks"], 1)]
    if state.get("checks"):
        lines.append("## checks")
        lines += [f"round {r.get('round') or 0}: `{r['cmd']}` {r['status'].upper()}: {r['reason']}" for r in state["checks"]]
    if state.get("escalations"):
        lines.append("## escalations")
        lines += [f"{e['step']} -> {e['model']}: {e['reason']}" for e in state["escalations"]]
    follow = [f"poll: {poll_text(p)}" for p in state.get("polls") or []]
    follow += [f"triage #{t['id']}: {t['action']} ({t['reason']})" for t in state.get("triage") or []]
    for f in state.get("follow_ups") or []:
        what = f"comments {', '.join(map(str, f['ids']))}" if f.get("ids") else f"sha {str(f.get('sha'))[:7]}"
        line = f"{f['step']} ({what}{', fresh session' if f.get('fresh_session') else ''}): {f['result']}"
        follow.append(line + (f" {f['commit']}" if f.get("commit") else ""))
    if state.get("needs_human"):
        follow.append(f"needs a human: {state['needs_human']['reason']}")
    follow += [f"restart: {'abandoned PR' if o['was'] == 'abandoned' else 'stopped by a reported injection'}, started fresh "
               f"on {state.get('branch') or 'a new branch'}" if o["was"] in ("abandoned", "injection")
               else f"override: {o['was']} cleared by `agent-kit address` (ci rounds {o['ci_rounds'] or 0}, "
                    f"comment rounds {o['comment_rounds'] or 0})" for o in state.get("overrides") or []]
    return lines + stale_lines(state) + (["## follow-up", *follow] if follow else []) + refine_lines(state) \
        + parallel_lines(state) + lessons_lines(state) + _perspective_lines(state) + (["## stages", *stages.lines(state["stages"])] if state.get("stages") else [])


def _perspective_lines(state):
    rows = perspectives.log_lines(state.get("reviews"))
    return ["## perspectives", *rows] if rows else []


def lessons_lines(state):
    """`agent-kit log`: where the ticket's learned lessons went (kb.inbox) and how many secrets were redacted."""
    x = state.get("lessons")
    if not x:
        return []
    if x.get("mode") == "inbox":
        line = f"{x['written']} to {x['dir']}/" + (f" ({', '.join(x['files'])})" if x.get("files") else "")
    else:
        line = f"{x['written']} added to gotchas/conventions (kb.inbox off)"
    if x.get("redacted"):
        line += f"; {plural(x['redacted'], 'secret-like string')} redacted"
    return ["## lessons", line]


def stale_lines(state):
    """`agent-kit log`: every triage result (loop.triage) in order."""
    rows = [f"{x['action']} ({x['point']}): {x['evidence']}" for x in state.get("stale") or []]
    return ["## stale", *rows] if rows else []


def last_stale(state, actions=("stale",)):
    """The last triage result with one of actions (an abandoned run: recorded since it was abandoned), or None."""
    since = (state.get("abandoned") or {}).get("ts") or 0 if state.get("status") == "abandoned" else 0
    return next((x for x in reversed(state.get("stale") or []) if x["action"] in actions and (x.get("ts") or 0) >= since),
                None)


def stale_note(state, labels):
    """`agent-kit status` for a run found stale (an abandoned one: since it was abandoned): the last stale result."""
    last = last_stale(state)
    return f"stale: {last['point']} · {last['evidence']}; labelled {labels['refine']}" if last else ""


def refine_waits(state):
    """A refine proposal is posted and not applied yet: the ticket waits for a human."""
    return bool((state.get("refine") or {}).get("proposed") and not (state.get("refine_apply") or {}).get("done"))


def refine_note(state):
    """One line on a run's refine result for `agent-kit status`; "" when there is nothing to say."""
    rf, ap = state.get("refine") or {}, state.get("refine_apply") or {}
    if ap.get("done"):
        return "applied: " + (f"split -> {', '.join('#%d' % x for x in ap['created'])}" if ap.get("created")
                              else "criteria written into the body")
    if rf.get("proposed"):
        return f"proposal posted ({rf.get('source')})"
    if rf and not rf.get("ok"):
        return "not ready: " + "; ".join(rf.get("reasons") or [])
    return ""


def refine_lines(state):
    rf, ap = state.get("refine"), state.get("refine_apply") or {}
    if not rf and not ap:
        return []
    lines = ["## refine"]
    if rf:
        verdict = "READY" if rf.get("ok") else f"NOT READY ({'; '.join(rf.get('reasons') or [])})"
        lines.append(f"{rf.get('mode')}: {verdict}, {state.get('refine_checks') or 1} check(s)")
        if rf.get("proposed"):
            lines.append(f"proposal posted ({rf.get('source')}): {rf.get('criteria_proposed', 0)} criteria, "
                         f"{rf.get('split', 0)} split, {rf.get('questions', 0)} question(s)")
    if ap:
        lines.append(refine_note({"refine_apply": {**ap, "done": True}}) + ("" if ap.get("done") else " (unfinished)"))
    return lines


def parallel_lines(state):
    p, lines = state.get("parallel"), []
    if p:
        left = "; ".join(f"#{x['number']} {x['why']}" for x in p.get("left") or [])
        lines += ["## parallel", f"batch {', '.join('#%d' % x for x in p['batch'])} in {p.get('slots')} slot(s)"
                  + (f"; left out: {left}" if left else "")]
        if p.get("pid"):
            lines.append(f"child pid {p['pid']}: exit {p.get('exit')} after {p.get('secs')}s")
    if state.get("locks"):
        lines += ["## locks", *[f"{x['event']} pid {x.get('pid')}" for x in state["locks"]]]
    return lines


def states(runs_dir):
    """Every run's state.json under runs_dir, in ticket-number order (summary.build takes them)."""
    return [{"number": int(p.name), **(read_json(p / "state.json", {}) or {})} for p in run_dirs(runs_dir)]


def render(rep):
    if not rep["rows"]:
        return "no runs"
    def cells(row):
        return [f"{row[k]:.2f}" if k in MONEY else str(row.get(k, "")) for _, k in COLUMNS]
    table = [[h for h, _ in COLUMNS], *map(cells, rep["rows"]), cells({**rep["total"], "key": "total"})]
    widths = [max(len(r[i]) for r in table) for i in range(len(COLUMNS))]
    text = "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in table)
    by = rep.get("perspectives")
    return text + ("\nperspectives: " + ", ".join(f"{k} ${v:.2f}" for k, v in by.items()) if by else "")
