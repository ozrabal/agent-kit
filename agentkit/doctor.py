"""Setup checks before a run: tools, gh and claude auth, config, tracker labels, base branch, gates, knowledge base.
No LLM. Each check returns results {name, ok, warn, hint}; the hint says how to fix a failure.
A warning (ok but worth a look) does not fail doctor."""
import json
import os
import sys
import time

from . import agentenv, allowlist, backlog, checks, container, hooks, inbox, kb, kbhome, notes, perspectives, protect, report, retro, riskscan, scope, spend, stages, summary, tdd, tracker, trust
from .config import DEFAULTS, RETRO_LOG, config_path, runs_dir, unknown_keys
from .util import plural, read_json, read_jsonl, sh

TOOLS = {
    "git": "install git",
    "gh": "install the GitHub CLI: https://cli.github.com",
    "claude": "install Claude Code: https://docs.claude.com/en/docs/claude-code",
}


def result(name, ok, hint=""):
    return {"name": name, "ok": bool(ok), "warn": False, "hint": "" if ok else hint}


def info(name, note):
    """Passed, with a note shown on the OK line."""
    return {"name": name, "ok": True, "warn": False, "hint": note}


def warning(name, hint):
    return {"name": name, "ok": True, "warn": True, "hint": hint}


def _succeeds(run, cmd, cwd=None):
    """True when the command exits 0; False when it fails or the binary is missing."""
    try:
        return run(cmd, cwd=cwd, check=False).returncode == 0
    except (FileNotFoundError, OSError):
        return False


def check_tools(ctx):
    return [result(t, _succeeds(ctx.run, [t, "--version"]), hint) for t, hint in TOOLS.items()]


def check_python(ctx):
    return [result("python", sys.version_info >= (3, 10), "agent-kit needs Python 3.10 or newer")]


def check_gh_auth(ctx):
    return [result("gh auth", _succeeds(ctx.run, ["gh", "auth", "status"]), "run `gh auth login`")]


CLAUDE_KEYS = ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"]


def check_claude_auth(ctx):
    """`claude auth status` (free, no LLM call): its JSON says whether a login or key is set."""
    hint = "run `claude auth login` (or set an API key)"
    try:
        p = ctx.run(["claude", "auth", "status"], check=False)
    except (FileNotFoundError, OSError):
        return [result("claude auth", False, hint)]
    try:
        logged = p.returncode == 0 and json.loads(p.stdout or "").get("loggedIn") is True
    except (ValueError, AttributeError):
        return [warning("claude auth", "could not read `claude auth status`; check it by hand")]
    if logged:
        return [result("claude auth", True)]
    env = os.environ if ctx.environ is None else ctx.environ
    keys = [k for k in CLAUDE_KEYS if env.get(k)]  # `auth status` reports loggedIn false with only a key
    return [info("claude auth", f"{keys[0]} is set (not checked)")] if keys else [result("claude auth", False, hint)]


def check_config(ctx):
    path = config_path(ctx.cfg["_root"])
    if not path.exists():
        return [result("config", False, "run `agent-kit init`")]
    user = read_json(path)
    if not isinstance(user, dict):
        return [result("config", False, f"{path} is not a JSON object")]
    notes = [f"unknown keys (typo?): {', '.join(bad)}"] if (bad := unknown_keys(user, DEFAULTS)) else []
    notes += [f"guard.{k}: rename to guard.extra_{k} (it adds to the defaults, it cannot replace them)"
              for k in ctx.cfg["guard"].get("_old_keys") or []]
    return [warning("config", "; ".join(notes)) if notes else result("config", True)]


def check_labels(ctx):
    if ctx.cfg["tracker"]["type"] != "github":
        return []
    r = ctx.run(["gh", "label", "list", "--limit", "500", "--json", "name"], cwd=ctx.cfg["_root"], check=False)
    try:
        have = {x["name"] for x in json.loads(r.stdout or "[]")} if r.returncode == 0 else None
    except json.JSONDecodeError:
        have = None
    if have is None:
        return [result("labels", False, "could not list labels; check `gh auth status` and the repo remote")]
    missing = [l for l in ctx.cfg["tracker"]["labels"].values() if l not in have]
    return [result("labels", not missing, "create the missing labels: " + ", ".join(missing))]


def check_backlog(ctx):
    """tracker.type markdown: the backlog file on the base branch parses clean (backlog.problems); counts by status
    and the local changes not yet in the file."""
    if ctx.cfg["tracker"]["type"] != "markdown":
        return []
    md = tracker.Markdown(ctx.cfg, run=ctx.run)
    b, f = ctx.cfg["branch"], ctx.cfg["tracker"]["file"]
    try:
        text = md.base_text()
    except (RuntimeError, OSError) as e:
        return [result("backlog", False, str(e)[:300])]
    bad = backlog.problems(text)
    if bad:
        return [result("backlog", False, f"{f} on {b['remote']}/{b['base']}: " + "; ".join(bad[:10])
                       + (f" (+{len(bad) - 10} more)" if len(bad) > 10 else ""))]
    items = backlog.parse(text)
    counts = [f"{sum(i['status'] == s for i in items)} {s}" for s in backlog.STATUSES
              if any(i["status"] == s for i in items)]
    note = f"{f} on {b['remote']}/{b['base']}: {plural(len(items), 'item')} ({', '.join(counts)})"
    lc = md.local_changes()
    act = ([f"done here but not in the file: {', '.join(lc['done_not_in_file'])} (set Status: done and push)"]
           if lc["done_not_in_file"] else [])
    act += ([f"split items clash with pushed ones: {', '.join(lc['clashes'])} (give them a free number)"]
            if lc["clashes"] else [])
    local = [f"{plural(len(lc['changed']), 'item')} changed locally"] if lc["changed"] else []
    local += [f"split items not in the file yet: {', '.join(lc['added'])} (commit them)"] if lc["added"] else []
    local += [f"{plural(lc['notes_not_in_file'], 'note')} only local"] if lc["notes_not_in_file"] else []
    text = "; ".join([note, *act, *local])
    return [warning("backlog", text) if act else info("backlog", text)]


def check_base_branch(ctx):
    remote, base = ctx.cfg["branch"]["remote"], ctx.cfg["branch"]["base"]
    r = ctx.run(["git", "ls-remote", "--heads", remote, base], cwd=ctx.cfg["_root"], check=False)
    ok = r.returncode == 0 and bool((r.stdout or "").strip())
    return [result("base branch", ok, f"{remote}/{base} not found; set branch.base / branch.remote in .agent/config.json")]


def check_branch_protection(ctx):
    """What guards merges into branch.base; merge.policy auto refuses a base without required checks. PRs are on
    GitHub whatever the tracker."""
    base, mg = ctx.cfg["branch"]["base"], ctx.cfg["merge"]
    try:
        p = tracker.GitHubForge(ctx.cfg, run=ctx.run).base_protection(base)
    except (RuntimeError, OSError) as e:  # gh missing or failing: a warning, not a crash
        return [warning("branch protection", f"cannot read the protection of {base}: {str(e)[:200]}")]
    if p["required_checks"]:
        reviews = f", {plural(p['required_reviews'], 'required review')}" if p["required_reviews"] else ""
        return [info("branch protection", f"{base}: required checks {', '.join(p['required_checks'])}{reviews}")]
    refuses = mg["policy"] == "auto" and not mg["allow_unprotected"]
    if not p["readable"]:
        return [warning("branch protection", p["warning"] + ("; auto-merge refuses until it can see required checks "
                                                             "(or merge.allow_unprotected: true)" if refuses else ""))]
    note = f"{base}: no required checks" + (f" ({p['note']})" if p["note"] else "")
    if refuses:
        return [warning("branch protection", f"{note}: merge.policy auto will not merge; add required status checks "
                                             "to the base branch or set merge.allow_unprotected: true")]
    override = " (merge.allow_unprotected: auto-merge goes ahead)" if mg["policy"] == "auto" else ""
    return [info("branch protection", note + override)]


def check_gates(ctx):
    if not ctx.cfg["gates"]:
        return [result("gates", False, "no gates configured: add lint/test commands to `gates` in .agent/config.json")]
    if ctx.run_gates is None:
        return [result("gates", True)]
    rep = ctx.run_gates()
    failed = [r["name"] for r in rep["results"] if not r["ok"]]
    return [result("gates", not failed, "failing on this checkout: " + ", ".join(failed)
                   + " (run `agent-kit gates` for details)")]


def check_knowledge_base(ctx):
    ok = (kb.kdir(ctx.cfg, ctx.cfg["_root"]) / "files.jsonl").exists()
    return [result("knowledge base", ok, "run `agent-kit kb update`")]


def check_hooks(ctx):
    """A failure when `run` would refuse (guard.required: the guard hook not on <remote>/<base> nor in the user's
    settings); otherwise a warning for any other agent-kit hook missing from both settings files."""
    why = hooks.guard_refusal(ctx.cfg, ctx.cfg["_root"], ctx.user_settings, run=ctx.run)
    if why:
        return [result("hooks", False, why)]
    paths = [hooks.settings_path(ctx.cfg["_root"]), ctx.user_settings]
    gaps = [hooks.missing(read_json(p, {})) for p in paths]  # per settings file
    if not all(gaps):  # one file has every hook
        return [result("hooks", True)]
    closest = min(gaps, key=len)
    return [warning("hooks", "agent-kit hooks missing for " + ", ".join(closest) + ": run "
                    "`agent-kit hooks install` and commit .claude/settings.json")]


def _recent(ctx, keep):
    """Hook log rows within hooks.error_window_hours that keep(row) accepts, and the window in hours."""
    hours = ctx.cfg["hooks"]["error_window_hours"]
    since = time.time() - hours * 3600
    return [r for r in hooks.read_rows(ctx.cfg) if keep(r) and (r.get("ts") or 0) >= since], hours


def check_hook_errors(ctx):
    """Hooks never fail a session; their internal errors only show up in .agent/runs/hooks.jsonl."""
    errs, hours = _recent(ctx, lambda r: r.get("outcome") == hooks.ERROR)
    if not errs:
        return [result("hook errors", True)]
    last = errs[-1]
    return [warning("hook errors", f"{len(errs)} in the last {hours}h; latest ({last.get('event')} in "
                                   f"{last.get('cwd') or '?'}): {last.get('note')}")]


def _recent_blocks(ctx, event, name):
    """A warning naming the latest BLOCK row of a hook event in the window, else OK."""
    rows, hours = _recent(ctx, lambda r: r.get("event") == event and r.get("outcome") == hooks.BLOCK)
    if not rows:
        return [result(name, True)]
    last = rows[-1]
    return [warning(name, f"{len(rows)} in the last {hours}h; latest in {last.get('cwd') or '?'}: "
                          f"{last.get('note')} (`agent-kit log <issue>` shows the run)")]


def check_guard(ctx):
    """Guard denials are not errors, but each one is a session that tried to leave its scope."""
    return _recent_blocks(ctx, "guard", "guard denials")


def check_repeats(ctx):
    """Sessions told to stop retrying an identical failing tool call (the repeat hook, hooks.repeat_limit)."""
    limit = ctx.cfg["hooks"]["repeat_limit"]
    if limit <= 0:
        return [info("repeated failures", f"hooks.repeat_limit is {limit}: repeated failed tool calls are not tracked")]
    return _recent_blocks(ctx, "repeat", "repeated failures")


def check_tdd(ctx):
    """loop.tdd needs a gate to run the tests on the base; without one the check is always skipped."""
    t = ctx.cfg["loop"]["tdd"]
    if not t["enabled"]:
        return []
    if tdd.gate(ctx.cfg):
        return [result("tdd", True)]
    return [result("tdd", False, f"loop.tdd.gate '{t['gate']}' is not a gate name" if t["gate"] else
                   "no gate name contains 'test': set loop.tdd.gate to the gate that runs the tests")]


def _plan_first(lp):
    """loop.plan_first: a list of sizes S/M/L; loop.size: M and L, each {criteria, chars, paths} whole numbers >= 0."""
    pf, sz, bad = lp.get("plan_first"), lp.get("size"), []
    if not isinstance(pf, list):
        bad.append(f"loop.plan_first must be a list of sizes (got {pf!r})")
    elif unknown := [x for x in pf if x not in ("S", "M", "L")]:
        bad.append(f"loop.plan_first: unknown size(s) {', '.join(map(str, unknown))} (use S, M, L)")
    keys = ("criteria", "chars", "paths")
    ok = isinstance(sz, dict) and set(sz) == {"M", "L"} and all(
        isinstance(t, dict) and set(t) <= set(keys) and all(isinstance(v, int) and not isinstance(v, bool) and v >= 0
                                                            for v in t.values()) for t in sz.values())
    if not ok:
        bad.append("loop.size needs M and L, each with criteria, chars, paths as whole numbers >= 0 (0 = not used) "
                   f"(got {sz!r})")
    return result("plan_first", not bad, "; ".join(bad))


def check_loop_modes(ctx):
    """loop.refine is a known mode; loop.parallel runs need their own worktrees and PR slots."""
    lp, res = ctx.cfg["loop"], []
    mode = lp["refine"]
    res.append(result("refine", mode in ("off", "check", "auto"), f"loop.refine must be off, check or auto (got {mode!r})"))
    par, most = lp["parallel"], ctx.cfg["merge"]["max_open_prs"]
    if not isinstance(par, int) or isinstance(par, bool) or par < 1:
        res.append(result("parallel", False, f"loop.parallel must be a whole number >= 1 (got {par!r})"))
    elif par > 1 and ctx.cfg["workspace"]["mode"] != "worktree":
        res.append(result("parallel", False, "loop.parallel > 1 needs workspace.mode \"worktree\" (one checkout per ticket)"))
    elif par > most:
        res.append(warning("parallel", f"loop.parallel {par} > merge.max_open_prs {most}: at most {most} run at once"))
    else:
        res.append(result("parallel", True))
    q = lp["questions"]
    rounds_ok = isinstance(q.get("max_rounds"), int) and not isinstance(q.get("max_rounds"), bool) and q["max_rounds"] >= 1
    h = q.get("default_after_hours")
    hours_ok = h is None or (isinstance(h, (int, float)) and not isinstance(h, bool) and h > 0)
    res.append(result("questions", isinstance(q.get("enabled"), bool) and rounds_ok and hours_ok,
                      "loop.questions needs enabled true/false, max_rounds >= 1 and default_after_hours null or > 0 "
                      f"(got {q!r})"))
    res.append(_plan_first(lp))
    sc = lp.get("scope")
    try:
        if sc is not None:
            scope.parse(sc)
        res.append(result("scope", True))
    except ValueError as e:
        res.append(result("scope", False, f"loop.scope: {e}"))
    mg = ctx.cfg["merge"]
    if mg["policy"] not in ("pause", "auto") or mg["method"] not in ("merge", "squash", "rebase"):
        res.append(result("merge", False, f"merge.policy must be pause or auto (got {mg['policy']!r}), "
                                          f"merge.method merge, squash or rebase (got {mg['method']!r})"))
    elif mg["policy"] == "auto" and not mg["require_checks"]:
        res.append(warning("merge", "merge.policy auto with require_checks false: a PR with no CI checks "
                                    "(or before they start) is merged on local gates and review only"))
    else:
        res.append(result("merge", True))
    return res


def check_allow_bash(ctx):
    """Bash allowlist entries that let a session run any command (ticket text is untrusted)."""
    found, refused = allowlist.check(ctx.cfg)
    if not found:
        return [result("allow_bash", True)]
    then = ("run and address refuse to start until you narrow them or set implement.allow_unsafe_bash: true"
            if refused else "implement.allow_unsafe_bash is true, so run starts anyway")
    return [warning("allow_bash", "the Bash allowlist opens any command: "
                                  + "; ".join(map(allowlist.describe, found)) + f"; {then}")]


def check_review_patterns(ctx):
    """review.patterns entries that are not valid regexes (the review skips them)."""
    bad = riskscan.compiled(ctx.cfg["review"]["patterns"])[1]
    if not bad:
        return [result("review.patterns", True)]
    return [warning("review.patterns", f"not valid regexes, skipped by the review: {', '.join(map(str, bad))}")]


def check_review_perspectives(ctx):
    """review.perspectives: the ones that run on matching paths, or what is wrong with an entry."""
    persp = ctx.cfg["review"].get("perspectives")
    bad = perspectives.problems(persp, ctx.cfg["_root"])
    if bad:
        return [warning("review.perspectives", m) for m in bad]
    names = ", ".join(p["name"] for p in persp)
    return [info("review.perspectives", f"on matching paths: {names}" if names else "none")]


def check_stages(ctx):
    """loop.stages: a disabled core stage, an added stage at no named point or without run/prompt (skipped)."""
    bad = stages.config_problems(ctx.cfg["loop"]["stages"])
    return [warning("loop.stages", f"{m}; ignored") for m in bad] or [result("loop.stages", True)]


def check_secrets(ctx):
    """Secret names kept out of sessions and gates (names only); workspace.env ${VAR}s that are not set;
    literal workspace.env values whose names look like secrets (they sit in the committed config)."""
    missing = agentenv.env_error(ctx.cfg, ctx.environ)
    if missing:
        return [result("secrets", False, f"{missing}: export it before agent-kit runs, or fix the value")]
    note = agentenv.stripped_line(ctx.cfg, ctx.environ)
    literal = agentenv.literal_secrets(ctx.cfg)
    if literal:
        return [warning("secrets", f"workspace.env {', '.join(literal)} holds a literal value that looks like a "
                                   f"secret: use ${{VAR}} from your environment so it is not committed; {note}")]
    return [info("secrets", note)]


def check_container(ctx):
    """runner.type container: the runtime runs, the image is there (or is built / pulled on the first run) and has
    claude, python3 and git, and a Claude key or token is set (the host keychain is not reachable). Nothing in
    local mode unless runner.container has a bad value."""
    cfg, name = ctx.cfg, "container"
    bad = container.problems(cfg)
    if bad:
        return [result(name, False, "; ".join(bad))]
    if not container.enabled(cfg):
        return []
    rt = container.settings(cfg)["runtime"]
    try:
        up = ctx.run([rt, "info", "--format", "{{.ServerVersion}}"], check=False)
    except (FileNotFoundError, OSError):
        return [result(name, False, f"`{rt}` is not installed: install it or set runner.container.runtime")]
    if up.returncode != 0:
        return [result(name, False, f"`{rt} info` failed: start the {rt} daemon (Docker Desktop, podman machine)")]
    env = os.environ if ctx.environ is None else ctx.environ
    if not any(env.get(k) for k in container.AUTH):
        return [result(name, False, f"no Claude key in the environment: the container cannot use the host login; "
                                    f"export {container.AUTH[0]} (`claude setup-token`) or {container.AUTH[1]}")]
    try:
        src = container.image_source(cfg, cfg["_root"])
    except ValueError as e:
        return [result(name, False, str(e))]
    img = src["image"]
    if ctx.run([rt, "image", "inspect", img], check=False).returncode != 0:
        how = f"built from {src['dockerfile']}" if "dockerfile" in src else "pulled"
        return [warning(name, f"image {img} is not there yet: it is {how} on the first run (its tools not checked)")]
    r = ctx.run(container.probe_argv(cfg, img), check=False)
    missing = (r.stdout or "").split()
    if r.returncode != 0 or missing:
        return [result(name, False, f"image {img} lacks {', '.join(missing) or 'a working sh'}: the image must "
                                    f"have {', '.join(container.NEEDS)} on PATH")]
    net = container.settings(cfg)["network"]
    return [info(name, f"{rt}, image {img}; gates network {net}; only the worktree is writable")]


def check_trust(ctx):
    """Who may hand the loop a ticket (trust.py): a warning when anyone may, or when nobody may."""
    note, bad = trust.line(ctx.cfg), trust.problem(ctx.cfg)
    return [warning("trust", f"{note}: {bad}") if bad else info("trust", note)]


def check_protected(ctx):
    """The paths implement and fix sessions may not change (protect.py): a warning when kit internals are left out."""
    note = protect.line(ctx.cfg, protect.tracked_files(ctx.cfg, ctx.cfg["_root"], run=ctx.run))
    bad = protect.problem(ctx.cfg)
    return [warning("protected", f"{note}: {bad}") if bad else info("protected", note)]


def check_spend(ctx):
    """The spend caps, gate-fix round limits and turn limits in effect (spend.py); a warning when one looks wrong."""
    note, bad = spend.line(ctx.cfg), spend.problem(ctx.cfg)
    return [warning("spend", f"{note}: {bad}") if bad else info("spend", note)]


RECENT_DAYS = 7  # check_retries, check_triage and check_review_evidence look this far back


def check_retries(ctx):
    """gh errors `run --wait` retried in the last week (.agent/runs/retries.jsonl); a warning when it gave up."""
    n = report.retries(runs_dir(ctx.cfg), time.time() - RECENT_DAYS * 86400)
    if not n["retried"] and not n["gave_up"]:
        return [result("gh retries", True)]
    note = f"last {RECENT_DAYS} days: retried {n['retried']}, gave up {n['gave_up']}"
    if n["gave_up"]:
        last = n["last_gave_up"]
        return [warning("gh retries", f"{note} (last: {last.get('what')}: {last.get('error')}); "
                                      "check `gh auth status` and GitHub, then run again")]
    return [info("gh retries", f"{note} (transient gh errors)")]


def check_triage(ctx):
    """What the stale-ticket triage before implement checks (loop.triage), and what it found in the last week."""
    if not ctx.cfg["loop"]["triage"]:
        return [info("triage", "off (loop.triage false): every ready ticket goes to implement")]
    since, acts = time.time() - RECENT_DAYS * 86400, []
    d = runs_dir(ctx.cfg)
    for f in sorted(d.glob("*/state.json")) if d.is_dir() else []:
        acts += [x.get("action") for x in (read_json(f, {}) or {}).get("stale") or [] if (x.get("ts") or 0) >= since]
    return [info("triage", f"on: paths the ticket names deleted from the base, open PRs touching the same files "
                           f"(the ticket waits), a `Check:` line that already passes or is broken (implement "
                           f"allowlist); last {RECENT_DAYS} days: {acts.count('stale')} stale, "
                           f"{acts.count('waits')} waiting")]


UNPROVEN_SHARE, UNPROVEN_MIN = 0.25, 4  # check_review_evidence warns at this share of at least this many findings


def check_review_evidence(ctx):
    """Blocking findings of the review model (not `by: script`) in the last week that loop.prove downgraded (no
    file:line or evidence); a warning when they are a large share: the review model ignores the evidence rule."""
    since, block_on = time.time() - RECENT_DAYS * 86400, ctx.cfg["review"]["block_on"]
    fs = [f for st in report.states(runs_dir(ctx.cfg)) for rv in st.get("reviews") or [] if (rv.get("ts") or 0) >= since
          for f in rv.get("findings") or []
          if f.get("by") != "script" and (f.get("unproven") or f.get("severity") in block_on)]
    if not fs:
        return [result("review evidence", True)]
    bad = report.unproven(fs)
    note = f"last {RECENT_DAYS} days: {bad} of {len(fs)} blocking findings unproven ({report.UNPROVEN}, downgraded to minor)"
    if len(fs) >= UNPROVEN_MIN and bad / len(fs) >= UNPROVEN_SHARE:
        return [warning("review evidence", f"{note}; the review model skips the evidence rule: try a stronger "
                                           "models.review / models.review_light, see the review-*.log of those runs")]
    return [info("review evidence", note)]


REFUTED_SHARE, REFUTED_MIN = 0.25, 4  # check_review_verify warns at this share of at least this many verified findings


def check_review_verify(ctx):
    """Blocking findings the verifier checked in the last week (loop._verify); a warning when it refuted a large
    share: the review model reports problems the code does not have."""
    if not ctx.cfg["review"]["verify"]:
        return [info("review verify", "review.verify is off: blocking findings are not verified")]
    since = time.time() - RECENT_DAYS * 86400
    n = report.verdict_counts([f for st in report.states(runs_dir(ctx.cfg)) for rv in st.get("reviews") or []
                               if (rv.get("ts") or 0) >= since for f in rv.get("findings") or []])
    done, bad, left = n[report.CONFIRMED] + n[report.REFUTED] + n[report.UNDECIDED], n[report.REFUTED], n[report.UNVERIFIED]
    if not done + left:
        return [result("review verify", True)]
    note = (f"last {RECENT_DAYS} days: {bad} of {done} verified blocking findings refuted ({n[report.CONFIRMED]} "
            f"confirmed, {n[report.UNDECIDED]} undecided)" + (f"; {left} unverified (review.verify_max, errors or caps)" if left else ""))
    if done >= REFUTED_MIN and bad / done >= REFUTED_SHARE:
        return [warning("review verify", f"{note}; the review model reports problems the code does not have: try a "
                                         "stronger models.review / models.review_light, see the review-*.log and verify-*.log of those runs")]
    return [info("review verify", note)]


def check_checks(ctx):
    """Ticket `Check:` commands of the last week (the last round of each run): a warning for any that did not prove
    the change (passes on base, fails on the branch, refused, setup failed on base)."""
    if not ctx.cfg["loop"]["checks"]:
        return [info("checks", "loop.checks is off: ticket `Check:` lines are not run after gates")]
    since = time.time() - RECENT_DAYS * 86400
    rows = [(st, r) for st in report.states(runs_dir(ctx.cfg)) for r in checks.last(st.get("checks"))
            if (r.get("ts") or 0) >= since]
    if not rows:
        return [result("checks", True)]
    bad = [f"#{st.get('number')} `{r['cmd']}` {r['status']}" for st, r in rows if checks.unproven([r])]
    note = f"last {RECENT_DAYS} days: {len(rows) - len(bad)} of {len(rows)} ticket checks proven"
    if bad:
        return [warning("checks", f"{note}; not proven: {', '.join(bad)} (`agent-kit log <n>`, ## checks)")]
    return [info("checks", note)]


def check_injection(ctx):
    """Runs (and retros) in the last week where a model reported external text that tried to instruct it: each
    stopped at needs_human; a human must read the ticket, comment or log it quoted."""
    since, runs = time.time() - RECENT_DAYS * 86400, runs_dir(ctx.cfg)
    hits = [(st, x) for st in report.states(runs) for x in st.get("injection") or [] if (x.get("ts") or 0) >= since]
    retros = [x for x in read_jsonl(runs / RETRO_LOG) if x.get("mode") == "injection" and (x.get("ts") or 0) >= since]
    if not hits and not retros:
        return [result("injection", True)]
    where = [f"#{st.get('number')} ({x.get('step')})" for st, x in hits] + ([f"retro {len(retros)}x"] if retros else [])
    first = hits[0][0].get("number") if hits else None
    return [warning("injection", f"last {RECENT_DAYS} days: possible prompt injection reported in {', '.join(where)}; "
                                 "check the quoted text" + (f" (`agent-kit log {first}`)" if first else "")
                                 + ", then start the ticket again or close it")]


def check_retro(ctx):
    """Repeated gate errors, findings or denials in the runs since the last retro that asked the LLM
    (or found nothing to learn): a sign the same mistakes cost tokens again."""
    done = [x for x in read_jsonl(runs_dir(ctx.cfg) / RETRO_LOG) if x.get("mode") in ("llm", "nothing")]
    since = done[-1].get("ts") if done else None
    agg = retro.scan(ctx.cfg, since)
    if not retro.repeated(agg):
        return [result("retro", True)]
    return [warning("retro", f"in {agg['runs']} runs {'since the last retro' if since else 'and no retro yet'}: "
                             f"{len(agg['errors'])} repeated gate errors, {len(agg['findings'])} review findings, "
                             f"{len(retro.repeated_denials(agg))} denied tools: run `agent-kit retro`")]


def check_inbox(ctx):
    """Learned lessons waiting in the knowledge-base inbox (never in a context pack until promoted)."""
    o = inbox.overview(ctx.cfg, ctx.cfg["_root"], ctx.now)
    direct = "new lessons go straight into gotchas/conventions"
    if not o["count"]:
        return [result("inbox", True) if ctx.cfg["kb"]["inbox"] else info("inbox", f"off (kb.inbox false): {direct}")]
    tail = "" if ctx.cfg["kb"]["inbox"] else f"; kb.inbox is off: {direct}"
    if o["stale"]:
        return [warning("inbox", f"{len(o['stale'])} of {plural(o['count'], 'lesson')} waiting longer than "
                                 f"{ctx.cfg['kb']['inbox_days']} days ({inbox.oldest_text(o)}, {o['oldest_file']}): "
                                 f"`agent-kit kb inbox`, then promote or reject{tail}")]
    return [info("inbox", f"{plural(o['count'], 'lesson')} waiting for review ({inbox.oldest_text(o)}): "
                          f"`agent-kit kb inbox`{tail}")]


def check_notes(ctx):
    """Notes `kb garden` would list (#63): expired, orphaned, stale, near-duplicate."""
    found = kb.garden(ctx.cfg, ctx.cfg["_root"])
    if not found:
        return [result("notes", True)]
    counts = [f"{n} {k}" for k, n in notes.counts(found)]
    tail = " (--apply marks them superseded)" if any(notes.marks(f) for f in found) else " (re-check them, update `verified`)"
    return [info("notes", ", ".join(counts) + ": `agent-kit kb garden`" + tail)]


def check_kb_index(ctx):
    """The index home (#51): a failed last refresh, merged tickets whose index is not published yet."""
    cfg = ctx.cfg
    o = kbhome.overview(cfg)
    r, n, every = o["last_refresh"], o["unpublished"], cfg["kb"]["publish_every"]
    if r and r.get("error"):
        return [warning("kb index", f"last index refresh failed: {r['error'][:200]}; context packs use the older "
                                    f"index until a refresh works (`agent-kit reconcile` tries again)")]
    if not n:
        return [result("kb index", True)]
    msg = f"{plural(n, 'merged ticket')} not published"
    if kbhome.publish_due(cfg, o):
        return [warning("kb index", f"{msg} (publish_every {every}): the last publish failed or was skipped; "
                                    f"`agent-kit kb publish`")]
    return [info("kb index", f"{msg}: `agent-kit kb publish` when convenient"
                             + (" (or set kb.publish_every)" if not every else ""))]


def check_needs_you(ctx):
    """Tickets waiting on you (summary.py Needs you): questions, needs-human, failed runs, refine proposals."""
    items = summary.build(report.states(runs_dir(ctx.cfg)))["needs_you"]
    if not items:
        return [result("needs you", True)]
    ts = [x["touched"] for x in items if x["touched"]]  # older runs have no touched stamp
    oldest = f" (oldest {report.ago(min(ts), ctx.now)})" if ts else ""
    return [warning("needs you", f"{plural(len(items), 'ticket')} need{'s' * (len(items) == 1)} you{oldest}: "
                                 + ", ".join(f"{x['key']} {x['action']}" for x in items)
                                 + "; `agent-kit status` has the links")]


CHECKS = [check_tools, check_python, check_gh_auth, check_claude_auth, check_container, check_config, check_labels, check_backlog, check_base_branch, check_branch_protection,
          check_gates, check_tdd, check_loop_modes, check_stages, check_allow_bash, check_review_patterns, check_review_perspectives, check_secrets, check_trust, check_protected,
          check_spend, check_triage, check_retries, check_needs_you, check_review_evidence, check_review_verify, check_checks, check_injection,
          check_knowledge_base, check_kb_index, check_inbox, check_notes, check_hooks, check_hook_errors, check_guard, check_repeats, check_retro]


class Ctx:
    def __init__(self, cfg, run, run_gates, user_settings, environ=None, now=None):
        self.cfg, self.run, self.run_gates, self.user_settings = cfg, run, run_gates, user_settings
        self.environ = environ  # None: os.environ
        self.now = now  # None: time.time() (checks that look at ages)


def check(cfg, run=sh, run_gates=None, user_settings=None, environ=None):
    """Run every check in CHECKS. run_gates: callable returning a gates report, or None to skip gates.
    user_settings: the user's Claude settings.json (default ~/.claude/settings.json). environ: None = os.environ."""
    ctx = Ctx(cfg, run, run_gates, user_settings or hooks.settings_path(), environ=environ)
    return [r for c in CHECKS for r in c(ctx)]


def all_ok(results):
    return all(r["ok"] for r in results)


def render(results):
    def line(r):
        if not r["ok"]:
            return f"FAIL {r['name']} -> {r['hint']}"
        if r["warn"]:
            return f"WARN {r['name']} -> {r['hint']}"
        return f"OK   {r['name']}" + (f" -> {r['hint']}" if r["hint"] else "")
    return "\n".join(map(line, results))
