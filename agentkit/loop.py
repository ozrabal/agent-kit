"""The ticket loop. Plain code decides everything; the LLM is called only to
implement, fix and review.

per ticket:  pick (script) -> label in-progress -> worktree + setup -> context pack (script)
             -> implement (LLM) -> autofix + gates (script) -> fix rounds (LLM, resumed session)
             -> commit -> review (lean LLM, diff only) -> fix rounds -> ticket note + lessons
             -> push -> PR (no generated index: the kit worktree refreshes it after a merge, `kb publish` ships it)
             From the worktree on these run as stages (stages.py, loop.stages): workspace, triage, implement,
             questions, quality, ship; each result is recorded, so a crashed run resumes after the last one.
between:     merge policy "pause": stop (or --wait: poll gh, no LLM) until the PR merges,
             then reconcile: label done, close issue, remove worktree.
             merge policy "auto": the same polls also merge a PR once CI is green and nothing is new.
"""
import contextlib
import hashlib
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from string import Template

from . import agentenv, allowlist, checks, claims, container, converge, followup, gates, hooks, inbox, kb, kbhome, llm, parallel, perspectives, plan, protect, questions, refine, report, riskscan, scope, spend, stages, stale, summary, tdd, trust, untrusted
from .config import CONVERGE_LOG, FIXING_REVIEW, FOLLOWING, IMPLEMENTING, KB_LOG, RETRIES_LOG, RETRY_SECONDS, RUNS_LOG, fmt, runs_dir
from .tracker import make, pr_number
from .util import PROMPTS_DIR, append_jsonl, clip, compact, log, one_line, out, plural, read_json, read_jsonl, sh, slug, write_atomic, write_json

IMPL_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "pr_sections": {"type": "array", "items": {
            "type": "object",
            "properties": {"heading": {"type": "string"}, "body": {"type": "string"}},
            "required": ["heading", "body"]}},
        "lessons": {"type": "array", "items": {"type": "string"}},
        "concerns": {"type": "array", "items": {"type": "string"}},
        "injection": untrusted.FIELD,
    },
    "required": ["summary", "pr_sections", "lessons", "concerns", "injection"],
}
IMPL_Q_SCHEMA = {**IMPL_SCHEMA,  # loop.questions: the implementer may stop and ask
                 "properties": {**IMPL_SCHEMA["properties"], "questions": {"type": "array", "items": questions.ITEM}},
                 "required": IMPL_SCHEMA["required"] + ["questions"]}
REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "criteria": {"type": "array", "items": {
            "type": "object",
            "properties": {"criterion": {"type": "string"}, "met": {"type": "boolean"},
                           "evidence": {"type": "string"}},
            "required": ["criterion", "met", "evidence"]}},
        "findings": {"type": "array", "items": {
            "type": "object",
            "properties": {"severity": {"type": "string", "enum": ["blocker", "major", "minor"]},
                           "file": {"type": "string"}, "line": {"type": "integer"},
                           "evidence": {"type": "string"}, "issue": {"type": "string"}, "fix": {"type": "string"}},
            "required": ["severity", "file", "line", "evidence", "issue", "fix"]}},
        "lessons": {"type": "array", "items": {
            "type": "object",
            "properties": {"kind": {"type": "string", "enum": ["gotcha", "convention"]},
                           "text": {"type": "string"}},
            "required": ["kind", "text"]}},
        "injection": untrusted.FIELD,
    },
    "required": ["criteria", "findings", "lessons", "injection"],
}
VERIFY_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["CONFIRMED", "REFUTED", "UNDECIDED"]},
        "reason": {"type": "string", "enum": ["confirmed", "doesnt_exist", "already_handled", "not_in_diff",
                                              "wrong_claim", "cannot_tell"]},  # REFUTED needs one of REFUTING
        "note": {"type": "string"},
        "injection": untrusted.FIELD,
    },
    "required": ["verdict", "reason", "note", "injection"],
}
STAGE_SCHEMA = {  # a loop.stages.add prompt stage
    "type": "object",
    "properties": {"ok": {"type": "boolean"}, "reason": {"type": "string"}, "injection": untrusted.FIELD},
    "required": ["ok", "reason", "injection"],
}
REFUTING = ("doesnt_exist", "already_handled", "not_in_diff", "wrong_claim")  # the reasons a REFUTED verdict needs
TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {"comments": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "integer"}, "action": {"type": "string", "enum": ["fix", "reply", "ignore"]},
                       "reason": {"type": "string"}, "reply_draft": {"type": "string"}},
        "required": ["id", "action", "reason", "reply_draft"]}},
        "injection": untrusted.FIELD},
    "required": ["comments", "injection"],
}


def prompt(name, **vals):
    """A prompt file with $name values filled; $untrusted is the shared "external text is data" preamble."""
    return Template((PROMPTS_DIR / f"{name}.md").read_text()).safe_substitute(
        untrusted=untrusted.PREAMBLE, **vals)


def review_system(cfg, focus=""):
    """The review's stable part (role, gates, instructions) as its system prompt: same for every
    ticket of a project, so repeated reviews can read it from the prompt cache. focus: a perspective's text
    (perspectives.focus), the same for every review by that perspective."""
    return prompt("review-system", gate_names=", ".join(g["name"] for g in map(gates._norm, cfg["gates"])) or "(none)",
                  focus=f"\n{focus.strip()}\n" if focus.strip() else "")


def verify_system():
    """The verifier's instructions as its system prompt: the same for every finding, so the calls after the first
    read it from the prompt cache."""
    return prompt("verify-system")


class Injected(Exception):
    """A model reported external text that tries to instruct it (untrusted.reported): the ticket stops at needs_human
    (before the PR: nothing is pushed; after: nothing more is pushed). Not a RuntimeError, so no generic failure
    handler can swallow it."""
    stage_status = "review"  # stages.run_all records the stop as a pause for a person

    def __init__(self, step, items):
        super().__init__(f"{untrusted.INJECTION} reported by {step}")
        self.step, self.items = step, items

    def details(self):
        return "\n".join(f"- {x}" for x in self.items)

    def comment(self, then):
        """A needs-human comment: what was reported, then what happened and what to do (then)."""
        reason = str(self)
        return f"## Needs a human\n\n{reason[0].upper()}{reason[1:]}:\n{self.details()}\n\n{then}"


class GaveUp(RuntimeError):
    """`run --wait`: a gh call still failed after every retry (Loop._retrying)."""


RESTART_KEEPS = ("number", "key", "title", "scope", "refine", "refine_checks", "refine_apply", "parallel", "locks",
                 "previous", "overrides", "stale")  # what an abandoned ticket keeps when it starts fresh (Loop._restart)


class Run:
    """State of one ticket, persisted in <repo>/.agent/runs/<number>/state.json."""

    def __init__(self, cfg, number):
        self.dir = runs_dir(cfg) / str(number)
        self.file = self.dir / "state.json"
        self.s = read_json(self.file, {"number": number})
        self.cost_log = self.dir / "cost.jsonl"

    def __getitem__(self, k):
        return self.s.get(k)

    def set(self, **kv):
        self.s.update(kv, touched=int(time.time()))  # summary.touched: what one `agent-kit run` changed
        write_json(self.file, self.s)

    def reset(self, keep, **kv):
        """Drop every key not in keep, set kv, write. Returns what was dropped."""
        dropped = {k: v for k, v in self.s.items() if k not in keep}
        self.s = {k: v for k, v in self.s.items() if k in keep}
        self.set(**kv)
        return dropped


def all_runs(cfg):
    return [Run(cfg, int(p.name)) for p in report.run_dirs(runs_dir(cfg))]


def _pathspec_excludes(patterns):
    res = []
    for p in patterns:
        g = p if "/" in p else "**/" + p
        if g.endswith("/*"):
            g = g[:-1] + "**"
        res.append(f":(exclude,glob){g}")
    return res


def has_criteria(body, heading="acceptance criteria"):
    """True when a ticket states acceptance criteria: such a heading (refine.criteria_heading) or a markdown checklist."""
    return refine.criteria(body, heading) is not None or bool(re.search(r"(?m)^\s*[-*]\s+\[[ xX]\]", body or ""))


TIERS = ("skip", "light", "full")
CONVERGE_TRIES = 3  # convergence checks of one scope and its merged tickets that may fail before it is given up
POLLS_KEPT = 50  # state.json keeps the last polls only; --wait polls every merge.poll_seconds
ENDED = ("pr_open", "needs_human", "failed", "done", "abandoned", "stale")  # run statuses that release the claim
WAITING = ("questions", "plan")  # run statuses waiting for a human's answer on the issue (questions, a plan to approve)
FRESH = (None, "abandoned", "stale")  # run statuses a picked ticket starts from scratch (no session to resume)
LOCKS_KEPT = 40  # state.json keeps the last lock events (taken, released, stale, busy)


def review_plan(cfg, changed, diff_lines, body="", reviewed=None, risky=()):
    """Whether the review runs and with which model: {"run", "model", "reason", "tier": skip|light|full}. Pure.
    reviewed: the highest tier an earlier round of this ticket ran; a re-review never goes below it.
    risky: riskscan matches in the added lines; any one makes a review of code full."""
    p = _plan(cfg, changed, diff_lines, body, risky)
    chosen = perspectives.select(cfg["review"].get("perspectives"), changed, cfg["models"]["review"]) if p["run"] else []
    if chosen:
        named = ", ".join(f"{x['name']} ({x['files'][0]})" for x in chosen)
        p = {"run": True, "model": cfg["models"]["review"], "tier": "full", "perspectives": chosen,
             "reason": (f"{p['reason']}; " if p["tier"] == "full" else "") + f"perspective {named}"}
    if reviewed and TIERS.index(p["tier"]) < TIERS.index(reviewed):
        model = cfg["models"]["review" if reviewed == "full" else "review_light"]
        p = {"run": True, "model": model, "tier": reviewed,
             "reason": f"{p['reason']}; kept {reviewed}: an earlier round was reviewed"}
    return p


def _plan(cfg, changed, diff_lines, body, risky=()):
    r, m = cfg["review"], cfg["models"]
    if kb.docs_only(changed, r["skip_paths"]):
        return {"run": False, "model": None, "reason": "docs only", "tier": "skip"}
    if risky:
        return {"run": True, "model": m["review"], "tier": "full",
                "reason": f"risky pattern {risky[0]['pattern']} at {riskscan.location(risky[0])}"}
    path = next((p for p in changed if r["risky_paths"] and kb.matches(p, r["risky_paths"])), None)
    if path:
        return {"run": True, "model": m["review"], "reason": f"risky path {path}", "tier": "full"}
    if changed and r["skip_under_lines"] > 0 and diff_lines <= r["skip_under_lines"] \
            and not perspectives.select(r.get("perspectives"), changed, None) and not has_criteria(body, cfg["refine"]["criteria_heading"]):
        return {"run": False, "model": None, "tier": "skip",
                "reason": f"{diff_lines} changed lines <= review.skip_under_lines ({r['skip_under_lines']})"}
    if not changed:
        return {"run": True, "model": m["review"], "reason": "no reviewable files listed", "tier": "full"}
    if diff_lines > r["light_max_lines"]:
        return {"run": True, "model": m["review"], "tier": "full",
                "reason": f"{diff_lines} changed lines > review.light_max_lines ({r['light_max_lines']})"}
    return {"run": True, "model": m["review_light"], "reason": f"{diff_lines} changed lines, ordinary paths",
            "tier": "light"}


def prove(findings, block_on, changed, exists):
    """findings with every blocking one (severity in block_on) that lacks evidence downgraded to minor and marked
    `unproven: <severity>`: no line >= 1, blank evidence, no file or one neither in the diff (changed) nor in the checkout
    (exists(path)). Such a finding cannot fail a round or start a fix round. Pure."""
    def proven(f):
        line = f.get("line")
        path = str(f.get("file") or "").strip()
        return (type(line) is int and line >= 1 and str(f.get("evidence") or "").strip()
                and bool(path) and (path in changed or exists(path)))
    return [f if f.get("severity") not in block_on or proven(f) else {**f, "severity": "minor", "unproven": f["severity"]}
            for f in findings]


def _in_checkout(ws, path):
    """True when path is a file inside the checkout ws (an absolute or `..` path is not)."""
    p = Path(path)
    return not p.is_absolute() and ".." not in p.parts and (Path(ws) / p).is_file()


def fix_model(cfg, rnd, last):
    """The model for fix round rnd of last: models.escalate on the last round when set, else models.implement."""
    m = cfg["models"]
    return m["escalate"] if m["escalate"] and rnd == last else m["implement"]


def _claimed_text(c):
    return f"claimed by {c['host']} since {time.strftime('%Y-%m-%d %H:%M', time.localtime(c['ts']))}"


class Loop:
    def __init__(self, cfg, claude=None, tracker=None, forge=None, child_cmd=None, keys=None, environ=None, sleep=time.sleep,
                 user_settings=None):
        self.cfg = cfg
        self.user_settings = user_settings  # the user's Claude settings (None: ~/.claude/settings.json)
        self.sleep = sleep  # the poll and retry waits of `run --wait` (tests pass a recorder)
        self.scope_spec = keys if keys is not None else cfg["loop"].get("scope")  # `--keys` over loop.scope
        self.scope = scope.parse(self.scope_spec) if self.scope_spec is not None else None  # ValueError: malformed
        self.claude = claude or llm.bound(cfg)  # tests pass a fake (and a fake tracker, and the command a parallel child runs)
        self.check_base = {}  # checks.prove base results ("<upstream sha> <cmd>") across review rounds
        self.environ = environ  # what sessions and gates start from (None: os.environ); secrets are removed
        self.run_start = None  # unix ts the `agent-kit run` started (the parent's, in a parallel child): run_max
        self.run_capped = False  # budget_usd.run_max was hit in this process: follow_up ends its pass
        self._told = set()  # (number, message) already logged by _told_once
        self.child_cmd = child_cmd or (lambda n: [sys.executable, "-m", "agentkit", "run", "--ticket", str(n)])
        self.root = Path(cfg["_root"])
        self.tr = tracker or make(cfg)
        self._forge = forge
        self.base = cfg["branch"]["base"]
        self.remote = cfg["branch"]["remote"]
        self.upstream = f"{self.remote}/{self.base}"
        self.me = cfg["loop"].get("claim_host") or claims.host()  # this machine in tracker claims

    @property
    def forge(self):
        """PR operations: the forge given, else the tracker's; looked up on first use."""
        return self._forge or self.tr.forge

    # --- reconcile and pick ----------------------------------------------
    def reconcile(self):
        """Merged PRs -> done, closed ones -> abandoned, unreported failed runs -> needs-human. A tracker error on
        one run is logged and leaves that run for the next reconcile; the others go on. Any merge -> one index refresh."""
        merged = []
        for r in all_runs(self.cfg):
            try:
                if self._reconcile_one(r):
                    merged.append(r)
            except RuntimeError as e:
                log(f"{r['key'] or '#' + str(r['number'])}: reconcile failed ({one_line(e)[:200]}); retried next time")
        retry = not merged and self._refresh_failed()
        if retry:  # the last refresh failed: try again, charged to the last merged ticket
            done = [r for r in all_runs(self.cfg) if r["merged"]]
            merged = sorted(done, key=lambda r: r["merged"])[-1:]
        if merged and self._refresh_index(merged, retry):
            o = kbhome.overview(self.cfg)
            if kbhome.publish_due(self.cfg, o):
                log(f"kb: {o['unpublished']} merged ticket(s) since the last publish "
                    f"(kb.publish_every {self.cfg['kb']['publish_every']}): publishing")
                self.publish_index()

    def _refresh_failed(self):
        r = kbhome.overview(self.cfg)["last_refresh"]
        return bool(r and r.get("error"))

    def _refresh_index(self, merged, retry=False):
        """kbhome.refresh after merges (or to retry a failed one): the index home moves to <remote>/<base> and
        summarizes new files, charged to the last merged ticket (caps apply). A row in kb.jsonl either way; a failure
        never stops the loop. True when refreshed."""
        c = self.cfg
        if not any(kb.has_index(c, d) for d in (kbhome.home(c), self.root)):
            return False  # no knowledge base in use
        run = merged[-1]
        row = {"ts": int(time.time()), "action": "refresh", "merged": [] if retry else [r["number"] for r in merged]}
        if retry:
            row["retry"] = True
        try:
            with self._kb_lock():
                res = kbhome.refresh(c, self.root, claude=self._summarizer(run), cost_log=run.cost_log,
                                     lock=self._git_lock)
            row.update({k: res[k] for k in ("head", "files", "changed", "llm")})
            why = "retrying the failed refresh" if retry else ", ".join('#%d' % n for n in row["merged"]) + " merged"
            log(f"kb: index refreshed at {res['head']} after {why} "
                f"({res['changed']} changed, {res['llm']} LLM summaries)")
        except (RuntimeError, OSError) as e:
            row["error"] = one_line(e)[:500]
            log(f"kb: index refresh failed ({row['error'][:200]}); context packs use the last index; "
                "the next reconcile tries again")
        append_jsonl(runs_dir(c) / KB_LOG, row)
        return "error" not in row

    def _reconcile_one(self, r):
        if r["status"] == "failed" and not r["failure_reported"]:
            self._report_failure(r)
        if r["status"] not in ("pr_open", "needs_human"):
            return
        pr = self.forge.pr_state(r["pr"]) if r["pr"] else self.forge.find_pr(r["branch"])
        if not pr:
            return
        if pr["state"] == "MERGED":
            log(f"{r['key']}: PR merged -> done")
            self.tr.set_status(r["number"], "wip", "done")
            self.tr.close(r["number"])
            self._cleanup(r)
            r.set(status="done", merged=int(time.time()))
            self._release(r["number"], r["key"], every=True)
            return True
        elif pr["state"] == "CLOSED":  # label first: a tracker error leaves the run for the next reconcile
            self.tr.remove_label(r["number"], "wip")
            self.tr.remove_label(r["number"], "needs_human")  # a draft PR of a failed run
            self._cleanup(r)
            self._release(r["number"], r["key"], every=True)
            r.set(status="abandoned", abandoned={"ts": int(time.time()), "pr": r["pr"] or pr.get("url")})
            t = self.cfg["tracker"]["labels"]
            log(f"{r['key']}: PR closed without merge -> abandoned; {t['wip']} and {t['needs_human']} removed, "
                f"worktree and local branch removed. Set {t['ready']} again to start it fresh")

    def publish_index(self):
        """`agent-kit kb publish`: the index home's generated files as one commit on kb.publish_branch (rebuilt from
        <remote>/<base>), and one PR, opened or updated. A row in kb.jsonl; an error is in the row, not raised."""
        c = self.cfg
        branch = c["kb"]["publish_branch"]
        row = {"ts": int(time.time()), "action": "publish", "branch": branch}
        try:
            self._kb_root()  # a repo the loop never ran on: the home from the main checkout's index
            with self._kb_lock():
                sha, files = kbhome.build(c, self.root, lock=self._git_lock)
                row["head"] = out(["git", "rev-parse", "--short", "HEAD"], cwd=kbhome.home(c))
            base = out(["git", "rev-parse", "--short", self.upstream], cwd=self.root)
            if base != row["head"]:
                row["base"] = base
                log(f"kb publish: the index is at {row['head']}, {self.base} at {base}: `agent-kit reconcile` "
                    f"refreshes it (after a merge it sees)")
            pr = self.forge.find_pr(branch)
            if not sha:
                row["result"] = "unchanged"
                log(f"kb publish: the index on {self.base} is current; no PR"
                    + (f" ({pr['url']} is now redundant: close it)" if pr and pr["state"] == "OPEN" else ""))
            else:
                kbhome.push(c, self.root, sha, branch, last=kbhome.last_commit(c), lock=self._git_lock)
                bf = runs_dir(c) / "kb-publish.md"
                write_atomic(bf, f"Refreshes the generated knowledge-base index, built at `{row['head']}` of "
                                 f"`{self.base}`: " + ", ".join(f"`{f}`" for f in files) + ".\n\nBuilt by "
                                 "`agent-kit kb publish` from the kit's index home. Ticket PRs never commit these "
                                 "files, so they cannot conflict on them. Generated files only.\n")
                if pr and pr["state"] == "OPEN":
                    self.forge.edit_pr_body(pr["number"], bf)
                    row.update(result="updated", pr=pr["url"])
                else:
                    if pr and pr["state"] == "CLOSED":
                        log(f"kb publish: {pr['url']} was closed without merge; opening a new PR")
                    row.update(result="opened", pr=self.forge.create_pr(self.base, branch, kbhome.TITLE, bf))
                row.update(commit=sha, files=files)
                log(f"kb publish: {row['result']} {row['pr']} ({len(files)} file(s) at {row['head']})")
        except (RuntimeError, OSError) as e:
            row["error"] = one_line(e)[:500]
            log(f"kb publish failed: {row['error'][:300]}")
        append_jsonl(runs_dir(c) / KB_LOG, row)
        return row

    def _cleanup(self, r):
        ws = r["ws"]
        if ws and self.cfg["workspace"]["mode"] == "worktree" and Path(ws).exists():
            sh(["git", "worktree", "remove", "--force", ws], cwd=self.root, check=False)
        sh(["git", "branch", "-D", r["branch"]], cwd=self.root, check=False)

    def candidates(self):
        """The tracker's ready, trusted candidates inside the scope (all of them without one)."""
        res = []
        for c in self._all_candidates():
            if c.get("untrusted"):
                continue
            held = None if c["unmet"] else self._held(c["number"])
            if held:
                self._told_once(c["number"], f"#{c['number']}: {_claimed_text(held)}; skipped")
                continue
            res.append(c)
        return res

    # --- claims across machines (claims.py, loop.claim_hours) --------------
    def _claim_hours(self):
        return self.cfg["loop"].get("claim_hours")

    def _held(self, n):
        """Another host's live claim on ticket n, or None (also with claims off)."""
        hrs = self._claim_hours()
        return claims.holder(self.tr.claims(n), self.me, time.time(), hrs) if hrs else None

    def _claim(self, n, key):
        """Claim ticket n for this host (replacing an orphaned claim), read the claims again: the earliest live one
        wins. True when this host holds the ticket; otherwise its own claim is released and the ticket skipped."""
        hrs, now = self._claim_hours(), time.time()
        if not hrs:
            return True
        def mine(cs):
            return any(c["host"] == self.me and claims.live(c, now, hrs) for c in cs)
        cs = self.tr.claims(n)
        held = claims.holder(cs, self.me, now, hrs)
        if not held and not mine(cs):
            self.tr.claim(n, self.me, int(now), over=next(iter(claims.orphaned(cs, now, hrs)), None))
            cs = self.tr.claims(n)  # read again: another host may have claimed at the same time (earliest wins)
            held = claims.holder(cs, self.me, now, hrs)
            if not held and not mine(cs):
                raise RuntimeError(f"{key}: the claim was not recorded in the tracker")
        if held:
            if mine(cs):
                self._release(n, key)
            log(f"{key}: {_claimed_text(held)}; skipped")
            return False
        return True

    def _release(self, n, key, every=False):
        """Release this host's claim on ticket n (every: all hosts' claims, the ticket has ended); a tracker error
        is logged (an unreleased claim expires)."""
        if not self._claim_hours():
            return
        try:
            self.tr.release(n, None if every else self.me)
        except RuntimeError as e:
            log(f"{key}: could not release the claim: {one_line(e)[:200]}; it expires after loop.claim_hours")

    def _all_candidates(self):
        """Ready candidates inside the scope, untrusted ones (trust.py) included: status shows why they wait."""
        cands = self.tr.candidates()
        return [c for c in cands if scope.matches(self.scope, c["key"], c["number"])] if self.scope else cands

    def _screen(self, dry=False):
        """Say why each untrusted ready ticket is not taken (once per reason); see _not_taken."""
        for c in self._all_candidates():
            if c.get("untrusted"):
                self._not_taken(c, c["untrusted"], dry)

    def _not_taken(self, issue, why, dry):
        """Log why a ticket is not taken. A body or title changed by an untrusted user after labelling (not on a dry
        call) goes back to the refine label with a comment, so a human checks the edit and labels it again."""
        n = issue["number"]
        self._told_once(n, f"trust: #{n} not taken: {why}")
        t = self.cfg["tracker"]["labels"]
        if why == trust.EDITED and not dry and t["ready"] in self.tr.get(n)["labels"]:
            self.tr.set_status(n, "ready", "refine")
            self.tr.issue_comment(n, f"Not taken as a ticket: {why}. A user who is not trusted (`pr.trusted_associations`) "
                                     f"changed the body or title after `{t['ready']}` was applied. Check the edit, then set "
                                     f"`{t['ready']}` again.\n\n{followup.MARKER}")
            log(f"trust: #{n} labelled {t['refine']}; check the edit and set {t['ready']} again")

    def in_scope(self, r):
        """True when the run's ticket is in the scope (or there is no scope)."""
        return not self.scope or scope.matches(self.scope, r["key"] or f"#{r['number']}", r["number"])

    def scope_runs(self):
        """In-scope runs the loop can still move on: a PR it polls, or questions whose answer resumes them.
        A needs_human run is not one: only you move it on, so a scoped run stops and reports it."""
        return [r for r in all_runs(self.cfg) if r["status"] in (*FOLLOWING, *WAITING) and self.in_scope(r)]

    def scope_left(self):
        """In-scope tickets that are not done, as '#<n> <title>: <why>' lines (logged when a scoped run stops)."""
        names, runs = self.cfg["tracker"]["labels"], {r["number"]: r["status"] for r in all_runs(self.cfg)}
        untrusted = {c["number"]: c.get("untrusted") for c in self._all_candidates()}
        lines = []
        for n, i in sorted(self.tr.issues().items()):
            key = self.tr.key(i)
            if not scope.matches(self.scope, key, n):
                continue
            unmet = [b for b in self.tr.blockers(i) if not self.tr.is_done(self.tr.get(b))]
            reasons = self._ready(i)["reasons"] if self.cfg["loop"]["refine"] != "off" else []
            why = undone_reason(i["labels"], names, self.tr.is_done(i), unmet, runs.get(n), reasons, untrusted.get(n))
            if why:
                lines.append(f"#{n} {i['title']}: {why}")
        return lines

    def _stopped(self, msg):
        """Log why the loop stops; with a scope, the in-scope tickets left undone, else the status."""
        log(msg)
        left = self.scope_left() if self.scope else self.status_lines()
        if self.scope and left:
            log(f"scope {self.scope_spec}: not done:")
        for l in left:
            log("  " + l)

    def waiting(self):
        return [r for r in all_runs(self.cfg) if r["status"] in ("pr_open", "needs_human")]

    def status_lines(self):
        """`agent-kit status`: ready, blocked and not-ready (refine) tickets, then runs. No LLM, no GitHub writes."""
        lines, shown, mode = [], set(), self.cfg["loop"]["refine"]
        if self.scope:
            lines.append(f"SCOPE   {self.scope_spec}")
        for c in self._all_candidates():
            chk = self._ready(c) if mode != "off" else {"ok": True}
            if c.get("untrusted"):
                lines.append(f"UNTRUSTED #{c['number']} {c['title']}: {c['untrusted']}")
            elif c["unmet"]:
                lines.append(f"BLOCKED #{c['number']} {c['title']} waits on {', '.join('#%d' % u for u in c['unmet'])}")
            elif self._claim_hours() and (cl := self._claim_line(c)):
                lines.append(cl)
            elif not chk["ok"]:
                shown.add(c["number"])
                lines.append(f"REFINE  #{c['number']} {c['title']}: not ready: {'; '.join(chk['reasons'])}")
            elif self.cfg["loop"]["triage"] and (hits := self._overlap(c, Run(self.cfg, c["number"]))[1]):
                lines.append(f"WAITS   #{c['number']} {c['title']}: {stale.overlap_text(hits)}")
            else:
                sz = self._size(c)[0]
                lines.append(f"READY   #{c['number']} {c['title']}" + (f" (size {sz}: plan first)" if plan.needs(self.cfg["loop"], sz) else ""))
        for r in filter(self.in_scope, all_runs(self.cfg)):
            if not r["status"]:  # refine records only (the ticket never ran)
                note = report.refine_note(r.s)
                if note and r["number"] not in shown:
                    waits = report.refine_waits(r.s)
                    labelled = f", labelled {self.cfg['tracker']['labels']['refine']}" if waits else ""
                    lines.append(f"REFINE  #{r['number']} {r['title']}: {note}{labelled}")
                continue
            if r["status"] not in ("done",):
                usd = sum((llm.cost_summary(r.cost_log) or {}).get(k, {}).get("usd", 0)
                          for k in (llm.cost_summary(r.cost_log) or {}))
                note = followup.status_note(r.s, self.cfg["loop"])
                if r["status"] == "questions":
                    note = f"waiting for your answer on issue #{r['number']} (round {r['question_rounds']})"
                if r["status"] == "plan":
                    note = f"waiting for your plan approval on issue #{r['number']} (round {r['plan_rounds']})"
                if r["status"] in ("stale", "abandoned"):  # an abandoned run found stale since keeps its status
                    note = report.stale_note(r.s, self.cfg["tracker"]["labels"]) or note
                if r["status"] == "failed":
                    note = (f"failed: {one_line((r['failure'] or {}).get('reason'))[:120]}; "
                            + report.failure_reported_text(r.s, self.cfg["tracker"]["labels"]))
                held = parallel.holder(r.dir / "lock")
                batch = (r["parallel"] or {}).get("batch") or []
                working = r["status"] in ("queued", IMPLEMENTING) or str(r["status"])[len(FIXING_REVIEW):].isdigit()
                if len(batch) > 1 and working:
                    note = (f"{note}; " if note else "") + "batch " + ", ".join(f"#{x}" for x in batch)
                if held:
                    note = f"locked by pid {held['pid']} since {time.strftime('%H:%M', time.localtime(held['ts']))}" \
                           + (f"; {note}" if note else "")
                lines.append(f"RUN     #{r['number']} {r['key']} status={r['status']} pr={r['pr'] or '-'} "
                             f"cost={spend.against_cap(r.s, r.cost_log, self.cfg, usd)}" + (f" | {note}" if note else ""))
        return lines

    def _claim_line(self, c):
        """CLAIMED (another host holds it) or ORPHAN (an old claim never released) status line, or None."""
        hrs, now, cs = self._claim_hours(), time.time(), self.tr.claims(c["number"])
        held = claims.holder(cs, self.me, now, hrs)
        if held:
            return f"CLAIMED #{c['number']} {c['title']}: {_claimed_text(held)}"
        old = [x for x in claims.orphaned(cs, now, hrs) if x["host"] != self.me]
        if old:
            return (f"ORPHAN  #{c['number']} {c['title']}: {_claimed_text(old[0])}, older than {hrs}h; "
                    f"it may be taken")
        return None

    def pick(self, number=None, dry=False):
        """The ticket to do next: `number`, or the lowest ready one with no unmet blockers. Each goes through
        refine() first, except a ticket whose run already exists (resuming). dry: the check only, nothing written."""
        mode = self.cfg["loop"]["refine"]
        mode = "check" if dry and mode == "auto" else mode
        if number:
            i = self.tr.get(number)
            c = {**i, "key": self.tr.key(i), "blocked_by": self.tr.blockers(i)}
            if Run(self.cfg, number)["status"] not in FRESH:
                return c  # resuming: checked when it started (an abandoned or stale one starts fresh: checked again)
            why = self.tr.untrusted(i)
            if why:
                self._not_taken(c, why, dry)
                return None
            return c if self.refine(c, mode, record=not dry) and self._triaged(c, dry) else None
        self._screen(dry)
        for c in self.candidates():
            if not c["unmet"] and self.refine(c, mode, record=not dry) and self._triaged(c, dry):
                return c
        return None

    # --- triage: is the ticket stale? (loop.triage, no LLM) ------------------
    def _triaged(self, issue, dry=False):
        """The pick-time points of the stale triage: a named path deleted from the base -> stale (refine label and
        a comment); another open PR touching the files the ticket names -> it waits (skipped, nothing written to
        the issue, picked again once that PR closes). True when the ticket may go on. dry: log only."""
        if not self.cfg["loop"]["triage"]:
            return True
        n, run = issue["number"], Run(self.cfg, issue["number"])
        if run["status"] not in FRESH:
            return True  # a run in progress (resuming) was triaged when it started
        words = stale.named(stale.ticket_text(issue))
        tracked = protect.tracked_files(self.cfg, self.root)
        gone = stale.gone(words, tracked, stale.deleted(self.cfg, self.root, words))
        if gone:
            self._stale(run, issue, stale.PATHS, f"{', '.join(f'`{g}`' for g in gone)} "
                                                 f"{'was' if len(gone) == 1 else 'were'} deleted from {self.upstream}",
                        "ready", dry)
            return False
        files, hits = self._overlap(issue, run, words, tracked)
        if hits:
            evidence = stale.overlap_text(hits)
            self._told_once(n, f"triage: #{n} waits: {evidence}; picked again once that PR closes")
            last = (run["stale"] or [{}])[-1]
            if not dry and (last.get("action"), last.get("evidence")) != ("waits", evidence):
                self._record_stale(run, stale.OVERLAP, "waits", evidence, prs=[h["number"] for h in hits])
            return False
        log(f"triage: #{n} ok: {len(words)} path-like word(s), none deleted; {len(files)} tracked file(s)"
            + (", no other open PR touches them" if files else ""))
        return True

    def _overlap(self, issue, run, words=None, tracked=None):
        """(tracked files the ticket names, open PRs other than its own that touch them: [{number, files}])."""
        words = stale.named(stale.ticket_text(issue)) if words is None else words
        tracked = protect.tracked_files(self.cfg, self.root) if tracked is None else tracked
        files = stale.ticket_files(words, tracked)
        hits = stale.overlap(files, self.forge.open_pr_files(), own_pr=pr_number(run["pr"]) if run["pr"] else None,
                             own_branch=run["branch"], number=issue["number"]) if files else []
        return files, hits

    def _record_stale(self, run, point, action, evidence, **extra):
        """Append a stamped triage result to state.json `stale` (agent-kit log, report, status)."""
        run.set(stale=(run["stale"] or []) + [_stamped({"point": point, "action": action, "evidence": evidence, **extra})])

    def _stale(self, run, issue, point, evidence, old, dry):
        """A stale ticket: label old -> refine, a `stale: <point> · <evidence>` comment, run status stale (an
        abandoned run keeps its status: _work restarts it on a new branch either way). dry: log only."""
        n = issue["number"]
        log(f"triage: #{n} stale: {point} · {evidence}" + ("" if dry else f"; labelled {self.cfg['tracker']['labels']['refine']}"))
        if dry:
            return
        self.tr.set_status(n, old, "refine")
        self.tr.issue_comment(n, stale.comment(point, evidence, self.cfg["tracker"]["labels"]))
        run.set(**_ident(issue), status=run["status"] if run["status"] == "abandoned" else "stale")
        self._record_stale(run, point, "stale", evidence)

    def _checks_of(self, issue, key):
        """[(command, why the allowlist refuses it or "")] of the ticket's `Check:` lines; [] when loop.<key> is off
        (triage: before implement, checks: after gates)."""
        if not self.cfg["loop"][key]:
            return []
        return [(cmd, allowlist.refuses(self.cfg, cmd)) for cmd in stale.check_commands(issue.get("body"))]

    def _check_stale(self, run, ws, issue):
        """The ticket's `Check:` commands, in the fresh worktree before implement (loop.triage). Any refused by the
        implement allowlist (then none runs) or broken (126/127), or all already passing (exit 0): stale, the
        worktree and branch removed (branch mode: the checkout goes back to the base first). Else (one still failing
        or timing out): still to do. True when stale."""
        checks = self._checks_of(issue, "triage")
        if not checks:
            return False
        refused = next(((cmd, why) for cmd, why in checks if why), None)
        if refused:
            evidence = f"`{refused[0]}` is not allowed: {refused[1]}"
        else:
            codes, notes = {}, []
            for cmd, _ in checks:
                code, secs = self._run_check(cmd, ws)
                codes[cmd] = code
                notes.append(f"`{cmd}`: exit {code} after {secs}s" if code is not None
                             else f"`{cmd}` timed out after {secs}s")
            evidence = stale.checks_verdict(codes)
            if not evidence:
                evidence = "; ".join(notes) + ": still to do"
                log(f"triage: #{issue['number']} check {evidence}")
                self._record_stale(run, stale.CHECK, "go", evidence)
                return False
        self._stale(run, issue, stale.CHECK, evidence, "wip", dry=False)
        if self.cfg["workspace"]["mode"] != "worktree":
            if sh(["git", "switch", self.base], cwd=self.root, check=False).returncode:
                sh(["git", "switch", "--detach", self.upstream], cwd=self.root, check=False)
        self._cleanup(run)
        return True

    def _run_check(self, cmd, ws):
        """(exit code or None on timeout, seconds) of a Check command (checks.run: no shell, gate env, loop.check_timeout)."""
        r = checks.run(cmd, ws, agentenv.gate_env(self.cfg, self.environ), self.cfg["loop"]["check_timeout"],
                       cfg=self.cfg)
        return r["code"], r["secs"]

    def _told_once(self, n, msg):
        """Log msg once per process (an untrusted or waiting ticket is skipped on every pass)."""
        if (n, msg) not in self._told:
            self._told.add((n, msg))
            log(msg)

    # --- refine: is the ticket ready? ----------------------------------------
    def _ready(self, issue):
        """refine.check of the ticket body, `Check:` commands judged by the implement allowlist."""
        return refine.check(issue.get("body"), self.cfg["refine"], lambda cmd: allowlist.refuses(self.cfg, cmd))

    def refine(self, issue, mode=None, record=True):
        """The script check (no LLM); on a failure in "auto" mode, one lean LLM proposal posted as a comment and
        the label swapped ready -> refine. At most one proposal per body version (state.json or the kit's
        comment). Returns True when the ticket may be implemented. record=False: check and log only."""
        c, n = self.cfg, issue["number"]
        mode = mode or c["loop"]["refine"]
        if mode == "off":
            return True
        chk = self._ready(issue)
        key = issue.get("key") or self.tr.key(issue)
        if chk["ok"]:
            sz, src = self._size(issue)
            log(f"refine: {key} ready ({chk['criteria']} criteria, size {sz} ({src})"
                + (": plan first)" if plan.needs(c["loop"], sz) else ")"))
        else:
            log(f"refine: {key} not ready: {'; '.join(chk['reasons'])}")
        if not record:
            return chk["ok"]
        run, bh = Run(c, n), refine.body_hash(issue.get("body"))
        prev = run["refine"] or {}
        row = {"ts": int(time.time()), "mode": mode, "ok": chk["ok"], "reasons": chk["reasons"],
               "criteria": chk["criteria"], "body_hash": bh, "proposed": False}
        if chk["ok"]:
            sz, src = self._size(issue)
            row["size"] = {"size": sz, "source": src}
        if prev.get("proposed") and prev.get("body_hash") == bh:
            row.update({k: prev[k] for k in ("proposed", "source", "split", "criteria_proposed", "questions") if k in prev})
        run.set(**_ident(issue, key), refine=row, refine_checks=(run["refine_checks"] or 0) + 1)
        if chk["ok"]:
            return True
        if mode != "auto":
            log(f"refine: {key} skipped (loop.refine=check: no proposal; `agent-kit refine {n}` makes one)")
        elif row["proposed"]:
            log(f"refine: {key} skipped: a proposal for this body is already posted; edit the issue, "
                f"or `agent-kit refine --apply {n}`")
        else:
            try:
                self._propose(run, issue, key, chk, row)
            except spend.CapReached as e:
                self._capped_in_refine(run, issue, key, e)
        return False

    def _refine_injected(self, run, issue, key, row, e):
        """No proposal is posted: the ticket goes ready -> needs_human with the reported text."""
        t, n = self.cfg["tracker"]["labels"], issue["number"]
        rf = {**row, "injection": e.items}
        url = None
        try:
            self.tr.set_status(n, "ready", "needs_human")
            url = self.tr.issue_comment(n, e.comment(f"No proposal was posted. Check the quoted text (ticket, comment, log or code), then set "
                                                     f"`{t['ready']}` again.\n\n{summary.ticket_md({**run.s, 'refine': rf}, self.cfg)}"
                                                     f"\n{followup.MARKER}"))
        except RuntimeError as err:
            log(f"refine: {key}: could not report the stop on issue #{n} ({str(err)[:200]})")
        run.set(refine={**rf, "url": url})
        log(f"refine: {key}: {e}; no proposal posted, labelled {t['needs_human']}")

    def _capped_in_refine(self, run, issue, key, e):
        """No proposal left in the caps. ticket_max: the ticket goes ready -> needs_human with a comment (only you
        move it on); run_max: it is left as it is, and the run stops at the top of its next pass."""
        if e.stop["cap"] == "run_max":
            self.run_capped = True
            log(f"refine: {key}: {e}; not taken, left as it is")
            return
        t = self.cfg["tracker"]["labels"]
        self.tr.set_status(issue["number"], "ready", "needs_human")
        rf = {**(run["refine"] or {}), "capped": str(e)}
        url = self.tr.issue_comment(issue["number"], f"Not taken as a ticket: {e} (in refine). Raise the cap or refine "
                                                     f"the ticket yourself, then set `{t['ready']}` again.\n\n"
                                                     f"{summary.ticket_md({**run.s, 'refine': rf}, self.cfg)}\n"
                                                     f"{followup.MARKER}")
        run.set(refine={**rf, "url": url})
        log(f"refine: {key}: {e}; labelled {t['needs_human']}")

    def _propose(self, run, issue, key, chk, row):
        """Post one proposal for this body version (or adopt the kit's comment that already holds it) and swap
        the label ready -> refine, so the ticket waits for a human."""
        c, n, bh = self.cfg, issue["number"], row["body_hash"]
        try:
            found = refine.latest(self._trusted_comments(n))
        except ValueError:  # a human broke the JSON of an older proposal: make a new one
            found = None
        if found and found.get("body_hash") == bh:
            prop, row["source"] = found, "comment"
            log(f"refine: {key}: proposal for this body found in an issue comment; not asking again")
        else:
            rf = c["refine"]
            text = prompt("refine", key=key, ticket=untrusted.ticket(issue["title"], issue.get("body")),
                          reasons="; ".join(chk["reasons"]), context=untrusted.wrap("context", self._context(issue, key)))
            prop, _ = self._llm(run, text, cwd=str(self.root), step="refine", budget_key="refine", model=c["models"]["refine"],
                                schema=refine.SCHEMA, lean=True, system=prompt("refine-system", max_criteria=rf["max_criteria"]),
                                tools="", timeout=c["loop"]["timeout_seconds"], env=agentenv.agent_env(c, self.environ))
            try:
                self._injected(run, "refine", prop)
            except Injected as e:
                self._refine_injected(run, issue, key, row, e)
                return
            row.update(source="llm", url=self.tr.issue_comment(n, refine.render_comment(prop, chk, bh, n)))
            log(f"refine: {key}: proposal posted ({len(prop['criteria'])} criteria, {len(prop['split'])} split, "
                f"{len(prop['questions'])} questions)")
        if c["tracker"]["labels"]["refine"] not in self.tr.get(n)["labels"]:
            self.tr.set_status(n, "ready", "refine")  # removes ready only when it is there
        row.update(proposed=True, split=len(prop.get("split") or []), criteria_proposed=len(prop.get("criteria") or []),
                   questions=len(prop.get("questions") or []))
        run.set(refine=row)
        log(f"refine: {key} labelled {c['tracker']['labels']['refine']}; set {c['tracker']['labels']['ready']} again when it is right")

    def refine_apply(self, n):
        """`agent-kit refine --apply <n>`: the latest trusted kit proposal (as a human may have edited it). A split
        creates the issues in order (labelled refine, "Blocked by" from the plan plus the parent's blockers),
        then closes the parent as not planned; else the criteria go into the body. Nothing gets the ready
        label: a human sets it. Progress is in state.json (refine_apply), so a rerun after a crash continues.
        Returns an exit code."""
        c, run, issue = self.cfg, Run(self.cfg, n), self.tr.get(n)
        key, t = self.tr.key(issue), c["tracker"]
        try:
            prop = refine.latest(self._trusted_comments(n))
        except ValueError as e:
            log(f"refine: {key}: {e}; fix the block in the comment and run again")
            return 1
        if not prop:
            log(f"refine: {key}: no proposal from agent-kit in the issue comments; run `agent-kit refine {n}` first")
            return 1
        done = run["refine_apply"] or {}
        if done.get("proposal") != prop.get("body_hash"):
            done = {}  # a newer proposal: start over
        if done.get("done"):
            log(f"refine: {key}: proposal already applied ({done['kind']}"
                + (f": {', '.join('#%d' % x for x in done['created'])}" if done.get("created") else "") + ")")
            return 0
        if prop.get("body_hash") != refine.body_hash(issue.get("body")):
            log(f"refine: {key}: the issue body changed since the proposal; applying it anyway")
        split = prop.get("split") or []
        errs = refine.split_errors(split)
        if split and errs:
            log(f"refine: {key}: cannot split: {'; '.join(errs)}; fix the block in the comment and run again")
            return 1
        row = {"ts": int(time.time()), "kind": "split" if split else "criteria", "created": done.get("created") or [],
               "proposal": prop.get("body_hash"), "commented": bool(done.get("commented")), "done": False}
        if split:
            blockers = self.tr.blockers(issue)
            for item in split[len(row["created"]):]:
                body = refine.split_body(item, row["created"], n, blockers, c["refine"]["criteria_heading"],
                                         t["blocked_by_heading"])
                made = self._split_made(n, item["title"], row["created"])  # created before a crash?
                if made:
                    log(f"refine: {key}: #{made} {item['title']} already exists; reusing it")
                else:
                    made = self.tr.create_issue(item["title"], body, [t["labels"]["refine"]])
                    log(f"refine: {key}: created #{made} {item['title']}")
                row["created"].append(made)
                run.set(refine_apply=row)
            made = ", ".join(f"#{x}" for x in row["created"])
            if not done.get("commented"):
                self.tr.issue_comment(n, f"Split into {made}. Closing this one; set {t['labels']['ready']} on each "
                                         f"part when it is right.\n\n{followup.MARKER}")
                row["commented"] = True
                run.set(refine_apply=row)
            self.tr.remove_label(n, "refine")
            self.tr.close(n, reason="not planned")
            log(f"refine: {key}: split into {made}; closed as not planned")
        elif prop.get("criteria"):
            self.tr.edit_body(n, refine.with_criteria(issue.get("body"), prop["criteria"], c["refine"]["criteria_heading"],
                                                      t["blocked_by_heading"], prop.get("checks") or ()))
            log(f"refine: {key}: {len(prop['criteria'])} criteria written into the body; set {t['labels']['ready']} "
                "when it is right")
        else:
            log(f"refine: {key}: the proposal has no criteria and no split; answer its questions in the issue")
            return 1
        run.set(**_ident(issue, key), refine_apply={**row, "done": True})
        return 0

    def _trusted_comments(self, n):
        """The issue's comments by trusted authors (pr.trusted_associations): only those can hold a proposal."""
        return [x for x in self.tr.issue_comments(n) if x.get("association") in self.cfg["pr"]["trusted_associations"]]

    def _split_made(self, parent, title, created):
        """An open issue an earlier, interrupted --apply already created for this split part, or None."""
        head = f"Split from #{parent}."
        for num, i in sorted(self.tr.issues().items()):
            if num not in created and i["state"] == "OPEN" and i["title"] == title and (i.get("body") or "").startswith(head):
                return num
        return None

    def _kb_root(self):
        """Where the loop reads the index: the index home (kbhome, at <remote>/<base>), created on first need from
        the main checkout's index (no LLM: refresh fills summaries after a merge). The main checkout when neither
        has an index."""
        c = self.cfg
        h = kbhome.home(c)
        if kb.has_index(c, h):
            return h
        if not kb.has_index(c, self.root):
            return self.root
        with self._kb_lock():
            return kbhome.ensure(c, self.root, lock=self._git_lock)

    def _kb_lock(self):
        """The index home is rewritten by refresh (reconcile, also from `address`) and read by packs and new
        worktrees: one at a time. Never nest it (flock is per open file: a nested take would wait forever)."""
        return parallel.flock(runs_dir(self.cfg) / "kb.lock")

    def _context(self, issue, key):
        """The context pack for a ticket from the index home."""
        c = self.cfg
        where = self._kb_root()
        if not kb.has_index(c, where):
            return "(no knowledge base yet)"
        related = [self.tr.key(self.tr.get(b)) for b in issue.get("blocked_by", [])]
        with self._kb_lock():
            return kb.context(c, where, f"{issue['title']}\n{issue['body']}", key=key, related_keys=related)

    # --- workspace ---------------------------------------------------------
    def workspace(self, run, issue):
        w = self.cfg["workspace"]
        branch = run["branch"] or fmt(self.cfg["branch"]["name"], self.cfg,
                                      key=issue["key"].lower().lstrip("#"), slug=slug(issue["title"].split(":", 1)[-1]))
        with self._git_lock():
            sh(["git", "fetch", self.remote, self.base], cwd=self.root)
        if w["mode"] == "worktree":
            ws = Path(fmt(w["dir"], self.cfg)).resolve() / branch
            if not ws.exists():
                ws.parent.mkdir(parents=True, exist_ok=True)
                with self._git_lock():
                    exists = sh(["git", "rev-parse", "--verify", branch], cwd=self.root, check=False).returncode == 0
                    args = [str(ws), branch] if exists else ["-b", branch, str(ws), self.upstream]
                    sh(["git", "worktree", "add", *args], cwd=self.root)
                for cmd in w["setup"]:
                    log(f"setup: {cmd}")
                    container.sh_for(self.cfg, self.environ)(fmt(cmd, self.cfg), cwd=ws,
                                                             env=agentenv.gate_env(self.cfg, self.environ), timeout=1800)
        else:
            ws = self.root
            if out(["git", "status", "--porcelain", *self._not_generated()], cwd=ws):
                raise RuntimeError("working tree not clean; commit or stash first (or use workspace.mode=worktree)")
            exists = sh(["git", "rev-parse", "--verify", branch], cwd=ws, check=False).returncode == 0
            sh(["git", "switch", branch] if exists else ["git", "switch", "-c", branch, self.upstream], cwd=ws)
        # A ticket worktree gets the fresh generated index for in-session `kb context`; _commit never adds it to
        # the branch. Branch mode works in the main checkout: never written there.
        src = self._kb_root()
        if w["mode"] == "worktree" and Path(src).resolve() != Path(ws).resolve():
            with self._kb_lock():
                for p in kb.generated(self.cfg):
                    if (Path(src) / p).is_file():
                        (Path(ws) / p).parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(Path(src) / p, Path(ws) / p)
        run.set(branch=branch, ws=str(ws))
        return ws

    # --- helpers -----------------------------------------------------------
    def _git_lock(self):
        """Parallel runs share the main repo's .git (config, refs): fetch, worktree add and push take turns."""
        return parallel.flock(runs_dir(self.cfg) / "git.lock")

    def _not_generated(self):
        """Pathspec of everything but the generated index: ticket branches never commit it (#51)."""
        return ["--", ".", *(f":(exclude,literal){p}" for p in kb.generated(self.cfg))]

    def _has_changes(self, ws):
        return bool(out(["git", "status", "--porcelain", *self._not_generated()], cwd=ws)) or bool(
            out(["git", "rev-list", f"{self.upstream}..HEAD"], cwd=ws))

    def _protect(self, run, ws, issue):
        """Record state.json `protected` (gate files of the base, protected paths the ticket names) for the guard
        and the protected-files check. Returns it."""
        p = protect.state(self.cfg, protect.tracked_files(self.cfg, ws), f"{issue['title']}\n{issue['body'] or ''}")
        run.set(protected=p)
        return p

    def _changes_protected(self, run, ws, issue):
        """The protected-files check in the quality rounds: a hit is a failed review entry and a failure with no
        fix rounds (the guard keeps fix sessions off these files, so only a human can resolve it). None when clean."""
        found = self._protected_findings(run, ws, issue)
        if not found:
            return None
        plan = {"run": False, "model": None, "reason": protect.ISSUE, "tier": "skip"}
        res = _stamped({"skipped": protect.ISSUE, "protected": True, "pass": False, "findings": found,
                        "criteria": [], "plan": plan})
        run.set(reviews=(run["reviews"] or []) + [res])
        return {"reason": protect.ISSUE, "details": _findings_md(found, [])}

    def _protected_findings(self, run, ws, issue=None):
        """protect.findings (no LLM) for the branch's changes, committed or not, renames as delete + add."""
        p = run["protected"] or self._protect(run, ws, issue or self.tr.get(run["number"]))
        base = out(["git", "merge-base", self.upstream, "HEAD"], cwd=ws)
        changed = out(["git", "diff", "--name-only", "--no-renames", base], cwd=ws).splitlines()
        changed += out(["git", "ls-files", "--others", "--exclude-standard"], cwd=ws).splitlines()
        changed = [f for f in changed if f not in kb.generated(self.cfg)]  # the worktree's copy, never committed
        own = self.tr.shipped_file
        if own in changed and run["backlog_ship"] and _sha256(Path(ws) / own) == run["backlog_ship"]:
            changed.remove(own)  # the loop's own ship commit (_ship_item), unchanged since
        found = protect.findings(list(dict.fromkeys(changed)), self.cfg["guard"]["protected"], p["files"], p["allowed"])
        if found:
            log(f"protected-files check: FAIL ({len(found)} file(s): {', '.join(f['file'] for f in found)})")
        return found

    def _commit(self, ws, msg):
        if out(["git", "status", "--porcelain", *self._not_generated()], cwd=ws):
            sh(["git", "add", "-A", *self._not_generated()], cwd=ws)
            sh(["git", "commit", "-q", "-m", msg], cwd=ws)

    def _llm(self, run, text, *, step, budget_key, **kw):
        """Every LLM call of the loop: the step budget lowered to what budget_usd.ticket_max and run_max leave, limits.max_turns,
        the ticket's cost log. Raises spend.CapReached (no call) when a cap leaves nothing."""
        c = self.cfg
        b = c["budget_usd"]
        counted = b["run_max"] is not None and self.run_start is not None  # address/refine commands: no run
        got = spend.allowance(b[budget_key], spend.ticket_spent(run.cost_log, spend.override_baseline(run.s)["since"]), b["ticket_max"],
                              spend.run_spent(runs_dir(c), self.run_start) if counted else 0.0,
                              b["run_max"] if counted else None)
        if got["stop"]:
            run.set(cap=_stamped({**got["stop"], "step": step}))
            log(f"{run['key'] or '#' + str(run['number'])}: {step}: {spend.cap_text(got['stop'])}; no call")
            raise spend.CapReached(got["stop"])
        if got["budget"] < c["budget_usd"][budget_key]:
            log(f"spend: {step} budget lowered to ${got['budget']:.2f} (budget_usd.{budget_key} "
                f"${c['budget_usd'][budget_key]:.2f}): that is what the caps leave")
        return self.claude(text, step=step, budget=got["budget"], max_turns=spend.turns(c, step),
                           cost_log=run.cost_log, **kw)

    def _summarizer(self, run):
        """kb.update's summary calls through _llm, so the caps count them (budget_usd.summarize)."""
        def call(text, *, budget=None, cost_log=None, **kw):
            return self._llm(run, text, budget_key="summarize", **kw)
        return call

    def _gates(self, ws):
        gates.autofix(self.cfg, ws)
        rep = gates.run(self.cfg, ws)
        log("gates: " + ", ".join(f"{r['name']}={'ok' if r['ok'] else 'FAIL'}" for r in rep["results"]))
        return rep

    def _impl(self, run, ws, text, step, resume=None, model=None, schema=IMPL_SCHEMA, budget=None):
        c = self.cfg
        with hooks.watch(c, ws, step):  # print the session's hook calls live
            res, sid = self._llm(
                run, text, cwd=ws, step=step, budget_key=budget or ("fix" if resume else "implement"),
                model=model or c["models"]["implement"], effort=c["effort"]["implement"],
                schema=schema, tools=c["implement"]["tools"], permission_mode=c["implement"]["permission_mode"],
                allow=allowlist.rules(c), resume=resume, persist=True, timeout=c["loop"]["timeout_seconds"],
                append_system=untrusted.PREAMBLE,  # on every call: a resumed session gets it again
                stream_log=run.dir / f"{step.replace(':', '-')}.log", env=agentenv.session_env(c, self.environ))
        sessions = (run["sessions"] or []) + [{"step": step.replace(":", "-"), "id": sid or resume}]
        run.set(session=sid or resume, sessions=sessions, impl=res)  # sessions: to match hook log rows
        self._injected(run, step, res)
        return res

    def _injected(self, run, step, res):
        """Raise Injected when the call reported injection; state `injection` keeps every report."""
        items = untrusted.reported(res)
        if items:
            run.set(injection=(run["injection"] or []) + [_stamped({"step": step, "items": items})])
            log(f"{run['key'] or '#' + str(run['number'])}: {step}: {untrusted.INJECTION}: " + "; ".join(items)[:300])
            raise Injected(step, items)

    def _review(self, run, ws, issue):
        c = self.cfg
        ex = _pathspec_excludes(c["review"]["exclude"])
        rng = f"{self.upstream}...HEAD"
        changed = out(["git", "diff", "--name-only", rng, "--", ".", *ex], cwd=ws).splitlines()
        numstat = out(["git", "diff", "--numstat", rng, "--", ".", *ex], cwd=ws)
        # a binary file shows "-\t-": count it as one line so it is never "zero lines changed"
        lines = sum(int(a) + int(d) if a.isdigit() and d.isdigit() else 1
                    for a, d, *_ in (l.split("\t") for l in numstat.splitlines() if l.count("\t") >= 2))
        hist = run["reviews"] or []
        ran = [rv["plan"]["tier"] for rv in hist if rv.get("plan") and rv["plan"]["run"]]
        diff = out(["git", "diff", "-U3", rng, "--", ".", *ex], cwd=ws)
        risky = riskscan.scan(diff, c["review"]["patterns"])
        bad = riskscan.compiled(c["review"]["patterns"])[1]
        if bad:
            log(f"review.patterns: skipped {len(bad)} that do not compile: {', '.join(map(str, bad))}")
        if risky:
            log(f"risky patterns: {len(risky)} ({', '.join(riskscan.location(m) for m in risky[:5])}"
                + (", ..." if len(risky) > 5 else "") + ")")
        plan = review_plan(c, changed, lines, issue["body"], reviewed=max(ran, key=TIERS.index, default=None),
                           risky=risky)
        log(f"review plan: {plan['tier'].upper()}{' ' + plan['model'] if plan['run'] else ''} ({plan['reason']})")
        if not plan["run"]:
            res = _stamped({"skipped": plan["reason"], "pass": True, "plan": plan, "risky": risky})
            run.set(reviews=hist + [res])
            return res, [], []
        stat = out(["git", "diff", "--stat", rng, "--", ".", *ex], cwd=ws)
        text = prompt("review", forced=riskscan.forced_section(risky), key=issue["key"], ticket=untrusted.ticket(issue["title"], issue["body"]),
                      conventions=kb.review_rules(c, ws, changed), base=self.upstream, stat=untrusted.wrap("diff", stat),
                      diff=untrusted.wrap("diff", clip(diff, c["review"]["diff_chars"])) + (
                          "\n(diff truncated: Read the remaining files listed in the stat)" if len(diff) > c["review"]["diff_chars"] else ""))
        def proven(fs):
            return prove(fs, c["review"]["block_on"], changed, lambda p: _in_checkout(ws, p))
        res, covered = (self._perspective_reviews(run, ws, text, plan, proven) if plan.get("perspectives")
                        else (None, None))
        if res is None:
            if covered is not None:
                log("review: no perspective answered: the general review runs instead")
            res = self._review_call(run, ws, text, step="review", model=plan["model"], system=review_system(c),
                                    log_name=f"review-{len(run['reviews'] or []) + 1}.log")
        if covered is not None:
            res = {**res, **covered}
        findings = proven(res["findings"])  # a perspective's are proven already: prove keeps them as they are
        unmet = [x for x in res["criteria"] if not x["met"]]
        res = _stamped({**res, "findings": findings, "plan": plan, "risky": risky,
                        "pass": not report.blocking(findings, c["review"]["block_on"]) and not unmet})
        run.set(reviews=(run["reviews"] or []) + [res])  # saved before verifying: an Injected stop keeps the review
        self._injected(run, "review", res)  # before any verify call
        if c["review"]["verify"]:
            res["findings"] = findings = self._verify(run, ws, findings, rng)
        block = report.blocking(findings, c["review"]["block_on"])
        res["pass"] = not block and not unmet
        run.set(reviews=(run["reviews"] or [])[:-1] + [res])
        unproven, disputed = report.unproven(findings), len(report.disputed(findings))
        log(f"review: {'PASS' if res['pass'] else 'FAIL'} ({len(block)} blocking, {len(unmet)} unmet criteria, "
            f"{len(findings) - len(block) - disputed} minor" + (f" ({unproven} unproven: {report.UNPROVEN})" if unproven else "")
            + (f", {disputed} disputed" if disputed else "") + ")")
        return res, block, unmet

    def _review_call(self, run, ws, text, *, step, model, system, log_name):
        """One lean review call (the general review or a perspective): REVIEW_SCHEMA, budget_usd.review."""
        c = self.cfg
        return self._llm(run, text, cwd=ws, step=step, budget_key="review", model=model, effort=c["effort"]["review"],
                         schema=REVIEW_SCHEMA, lean=True, system=system, tools=c["review"]["tools"],
                         timeout=c["loop"]["timeout_seconds"], stream_log=run.dir / log_name,
                         env=agentenv.agent_env(c, self.environ))[0]

    def _perspective_reviews(self, run, ws, text, plan, proven):
        """One review call per perspective of the plan (perspectives.step, its model, its focus in the system prompt),
        each answer's findings proven (proven(findings): loop.prove) then capped (perspectives.cap), all merged
        (perspectives.merge). Returns (answer or None when none answered, {perspectives: [{name, model, files,
        findings, dropped}], not_covered: [{name, reason}]}). A failed call or an answer without the schema's lists
        is not covered; a spend cap and Injected stop the review."""
        c = self.cfg
        rnd = len(run["reviews"] or []) + 1
        answers, ran, missed = [], [], []

        def not_covered(name, step, reason):
            missed.append({"name": name, "reason": reason})
            log(f"{step}: not covered ({reason})")

        for p in plan["perspectives"]:
            step = perspectives.step(p["name"])
            try:
                res = self._review_call(run, ws, text, step=step, model=p["model"],
                                        system=review_system(c, perspectives.focus(p["prompt"], ws)),
                                        log_name=f"review-{rnd}-{p['name']}.log")
            except spend.CapReached:
                raise
            except (RuntimeError, ValueError) as e:
                not_covered(p["name"], step, one_line(str(e))[:300])
                continue
            if not perspectives.valid(res):
                not_covered(p["name"], step, "no findings or criteria in the answer")
                continue
            self._injected(run, step, res)
            kept, dropped = perspectives.cap(proven(res["findings"]), c["review"]["block_on"])
            answers.append((p["name"], {**res, "findings": kept}))
            ran.append({"name": p["name"], "model": p["model"], "files": p["files"], "findings": len(res["findings"]),
                        "dropped": dropped})
            log(f"{step}: {plural(len(res['findings']), 'finding')}" + (f" ({dropped} past the cap dropped)" if dropped else ""))
        covered = {"perspectives": ran, "not_covered": missed}
        return (perspectives.merge(answers) if answers else None), covered

    def _verify(self, run, ws, findings, rng):
        """findings with `verify` {verdict, reason, note} on each blocking one of the review model (not by script):
        a fresh lean call (models.verify) per finding, up to review.verify_max, sees only the claim and its file's
        diff. One not checked (past the max, a failed call, a spend cap) gets verdict UNVERIFIED and still blocks."""
        c = self.cfg
        most, checked, n = c["review"]["verify_max"], list(findings), 0
        capped = None  # the spend cap message once a cap stopped verifying
        for i, f in enumerate(findings):
            if f["severity"] not in c["review"]["block_on"] or f.get("by") == "script":
                continue
            n += 1
            v = {"verdict": report.UNVERIFIED, "reason": capped or f"review.verify_max ({most})"}
            if n <= most and not capped:
                try:
                    v = self._verify_one(run, ws, f, rng, n)
                except spend.CapReached as e:  # a cap leaves nothing: the rest are not checked either
                    capped = v["reason"] = str(e)
                except RuntimeError as e:
                    v["reason"] = one_line(str(e))[:300]
            checked[i] = {**f, "verify": v}
            log(f"verify: `{report.finding_at(f)}` {v['verdict']}"
                + (f" ({v['reason']}): {v['note']}" if v.get("note") is not None else f": {v['reason']}"))
        if n:
            got = report.verdict_counts(checked)
            log(f"verify: {got[report.CONFIRMED]} confirmed, {got[report.REFUTED]} refuted, {got[report.UNDECIDED]} undecided"
                + (f", {got[report.UNVERIFIED]} unverified" if got[report.UNVERIFIED] else ""))
        return checked

    def _verify_one(self, run, ws, f, rng, n):
        """One verify call: the claim (where, evidence, issue; never the reviewer's fix) and the diff of its file."""
        c = self.cfg
        diff = out(["git", "--literal-pathspecs", "diff", "-U3", rng, "--", f["file"]], cwd=ws)
        claim = f"where: {report.finding_at(f)}\nevidence: {f.get('evidence', '')}\nissue: {f.get('issue', '')}"
        text = prompt("verify", claim=untrusted.wrap("findings", claim), base=self.upstream,
                      diff=untrusted.wrap("diff", clip(diff, c["review"]["diff_chars"]) if diff.strip()
                                          else "(no changes to this file in the diff)"))
        step = f"verify:{len(run['reviews'] or [])}-{n}"  # review round, finding
        res, _ = self._llm(run, text, cwd=ws, step=step, budget_key="verify", model=c["models"]["verify"],
                           schema=VERIFY_SCHEMA, lean=True, system=verify_system(), tools=c["review"]["tools"],
                           timeout=c["loop"]["timeout_seconds"], env=agentenv.agent_env(c, self.environ),
                           stream_log=run.dir / f"{step.replace(':', '-')}.log")
        res = res if isinstance(res, dict) else {}
        self._injected(run, step, res)
        if res.get("verdict") not in VERIFY_SCHEMA["properties"]["verdict"]["enum"]:
            return {"verdict": report.UNVERIFIED, "reason": "no verdict in the answer"}
        if res["verdict"] == report.REFUTED and res.get("reason") not in REFUTING:
            return {"verdict": report.UNVERIFIED, "reason": f"REFUTED without a refuting reason ({res.get('reason')})"}
        return {"verdict": res["verdict"], "reason": res.get("reason") or "", "note": one_line(res.get("note") or "")}

    # --- one ticket --------------------------------------------------------
    def do_ticket(self, issue, dry=False):
        c, n, key = self.cfg, issue["number"], issue["key"]
        run = Run(c, n)
        ctx = self._context(issue, key)
        gate_names = ", ".join(g["name"] for g in map(gates._norm, c["gates"])) or "(none)"
        ask = prompt("implement-questions").rstrip("\n") if c["loop"]["questions"]["enabled"] else ""
        impl_prompt = prompt("implement", key=key, number=n, ticket=untrusted.ticket(issue["title"], issue["body"]),
                             context=untrusted.wrap("context", ctx), gate_names=gate_names, pr_sections=", ".join(c["pr"]["sections"]),
                             questions=ask)
        if dry:
            print(impl_prompt)
            for cmd, why in self._checks_of(issue, "triage"):
                log(f"triage: {key} Check: `{cmd}` would be refused ({why}): stale" if why else
                    f"triage: {key} Check: would run `{cmd}` in the worktree before implement")
            for cmd, why in self._checks_of(issue, "checks"):
                if not why:
                    log(f"checks: {key} Check: `{cmd}` would run after gates (must fail on base, pass on the branch)")
            sz, src = self._size(issue)
            log(f"dry run: {key} size {sz} ({src}): " + ("a plan is posted for approval before implement"
                                                         if plan.needs(c["loop"], sz) else "no plan (loop.plan_first)"))
            spec = c["loop"]["stages"]
            log("dry run: stages " + " -> ".join(s.name + (" (disabled)" if stages.disabled(s, spec) else "")
                                                  for s in self.stage_list()))
            log(f"dry run: {key} would start; prompt is {len(impl_prompt)} chars (~{len(impl_prompt) // 4} tokens)")
            return True

        with self._ticket_lock(run, key) as busy:
            if busy:
                return False
            answers = plan_answers = None
            if run["status"] == "questions":
                answers = self._answers(run)
                if not answers:
                    log(f"{key}: still waiting for answers on issue #{n}")
                    return True
            if run["status"] == "plan":
                plan_answers = self._plan_answers(run)
                if not plan_answers:
                    log(f"{key}: still waiting for plan approval on issue #{n}")
                    return True
            try:
                claimed = self._claim(n, key)
            except RuntimeError as e:
                log(f"{key}: could not claim it in the tracker ({one_line(e)[:200]}); skipped")
                return False
            if not claimed:
                return False
            try:
                return self._work(run, issue, ctx, impl_prompt, answers, plan_answers)
            finally:
                if Run(c, n)["status"] in ENDED:
                    self._release(n, key)

    @contextlib.contextmanager
    def _ticket_lock(self, run, key):
        """Hold .agent/runs/<n>/lock (with a heartbeat) while working on a ticket or its PR. Yields None when held,
        or the live holder ({pid, ts}) when another run has it (the caller skips). Every event is logged and kept in
        state.json "locks"."""
        lock = run.dir / "lock"
        got = parallel.take(lock)
        if got["stale"] is not None:
            self._lock_event(run, "stale", got["stale"].get("pid"))
            log(f"{key}: stale lock of pid {got['stale'].get('pid')} removed (that run is gone)")
        if not got["taken"]:
            self._lock_event(run, "busy", got["holder"]["pid"])
            log(f"{key}: locked by pid {got['holder']['pid']} (another agent-kit run); skipped")
            yield got["holder"]
            return
        self._lock_event(run, "taken", os.getpid())
        log(f"{key}: lock taken (pid {os.getpid()})")
        try:
            with parallel.hold(lock):
                yield None
        finally:
            parallel.release(lock)
            self._lock_event(run, "released", os.getpid())
            log(f"{key}: lock released")

    def _lock_event(self, run, event, pid):
        run.set(locks=((run["locks"] or []) + [{"ts": int(time.time()), "event": event, "pid": pid}])[-LOCKS_KEPT:])

    def _work(self, run, issue, ctx, impl_prompt, answers=None, plan_answers=None):
        c, n, key = self.cfg, issue["number"], issue["key"]
        log(f"=== {key} (#{n}): {issue['title']}")
        fresh = run["status"] in (*FRESH, "queued")  # the Check runs once per fresh start (queued: a batch child)
        fresh = self._start_fresh(run) or fresh
        run.set(**_ident(issue, key), status=IMPLEMENTING)
        write_atomic(run.dir / "context.md", ctx)
        labels = c["tracker"]["labels"]
        if labels["wip"] not in self.tr.get(n)["labels"]:
            self.tr.set_status(n, "ready", "wip")
        if labels["needs_human"] in self.tr.get(n)["labels"]:  # a failed run started again (set_status updated it)
            self.tr.remove_label(n, "needs_human")
        x = {"run": run, "issue": issue, "impl_prompt": impl_prompt, "answers": answers, "fresh": fresh,
             "ctx": ctx, "plan_answers": plan_answers,
             "ws": None, "impl": None, "failure": None}
        spec = c["loop"]["stages"]
        seq = self.stage_list()
        at = next(i for i, s in enumerate(seq) if s.name == "ship")
        rec = _StageRec(run, x)
        try:
            res = stages.run_all(seq[:at], x, rec, spec)
            if res.status == stages.REVIEW:  # stale (refine), a plan or questions asked: the loop goes on
                return True
            if res.status == stages.BLOCKED:
                x["failure"] = x["failure"] or res.data or _stamped({"reason": res.reason, "details": res.details})
            x["impl"] = run["impl"]  # what quality left (also when it was replayed)
        except Injected as e:
            self._stop_injected(run, e)
            return False
        except (RuntimeError, llm.LLMError) as e:
            x["failure"] = _stamped({"reason": str(e)[:3000]})
            x["ws"] = Path(run["ws"]) if run["ws"] else None
            x["impl"] = run["impl"] or {"summary": "", "pr_sections": [], "lessons": [], "concerns": []}
        ws, failure = x["ws"], x["failure"]
        if ws is None or not self._has_changes(ws):
            run.set(status="failed", failure=failure, failure_reported=None)
            log(f"{key}: failed before any change: {failure['reason'][:300] if failure else ''}")
            self._report_failure(run)
            return False
        stages.run_all(seq[at:], x, rec, spec)
        return x.get("shipped", False)

    def _added_stage(self, entry, x):
        """A loop.stages.add stage: `run` (no shell, gate env, loop.check_timeout; exit 0 passes) or `prompt` (one
        lean call on the diff, models.review_light, budget_usd.verify). Fails: BLOCKED, the PR goes out as needs a human."""
        c, run, ws, name = self.cfg, x["run"], x["ws"], entry["name"]
        if entry.get("run"):
            r = checks.run(entry["run"], ws, agentenv.gate_env(c, self.environ), c["loop"]["check_timeout"], cfg=c)
            log(f"stage {name}: `{entry['run']}` exit {r['code']} after {r['secs']}s")
            if r["code"] == 0:
                return stages.Result(stages.DONE)
            return stages.Result(stages.BLOCKED, f"stage {name}: `{entry['run']}` " +
                                 (f"exited {r['code']}" if r["code"] is not None else f"timed out after {r['secs']}s"), "user")
        diff = out(["git", "diff", f"{self.upstream}...HEAD"], cwd=ws)
        text = prompt("stage", key=run["key"], rule=entry["prompt"], base=self.upstream,
                      ticket=untrusted.ticket(run["title"] or "", x["issue"].get("body") or ""),
                      diff=untrusted.wrap("diff", clip(diff, c["review"]["diff_chars"])))
        res, _ = self._llm(run, text, cwd=ws, step=f"stage:{name}", budget_key="verify", model=c["models"]["review_light"],
                           schema=STAGE_SCHEMA, lean=True, system=untrusted.PREAMBLE, tools="",
                           timeout=c["loop"]["timeout_seconds"], env=agentenv.agent_env(c, self.environ))
        self._injected(run, f"stage:{name}", res)
        if res.get("ok"):
            return stages.Result(stages.DONE)
        return stages.Result(stages.BLOCKED, f"stage {name}: {one_line(res.get('reason') or 'failed')[:300]}", "user")

    def stage_list(self):
        """The ticket's stages in order, loop.stages applied (stages.order)."""
        return stages.order([_Workspace(self), _Triage(self), _Plan(self), _Implement(self), _Questions(self), _Quality(self),
                             _Ship(self)], self.cfg["loop"]["stages"], self._added_stage)

    def _start_fresh(self, run):
        """An abandoned run, or one stopped by a reported injection, starts fresh (Loop._restart); True when it did.
        After an injection the old worktree and branch go too: nothing builds on code written under it."""
        if _stopped_by_injection(run):
            self._cleanup(run)
            self._restart(run, f"stopped: {run['failure']['reason']}", was=untrusted.KIND)
            return True
        if run["status"] == "abandoned":
            self._restart(run)
            return True
        return False

    def _stop_injected(self, run, e):
        """Before the PR: status needs_human, nothing pushed, the worktree kept; the issue goes in-progress ->
        needs-human with the reported text. A tracker error is logged (the run still stops)."""
        n, key, labels = run["number"], run["key"] or f"#{run['number']}", self.cfg["tracker"]["labels"]
        reason = str(e)
        run.set(status="needs_human", failure=_stamped({"reason": reason, "details": e.details(), "kind": untrusted.KIND}))
        folder = os.path.relpath(run.dir, self.root)
        url = None
        try:
            self.tr.set_status(n, "wip", "needs_human")
            url = self.tr.issue_comment(n, e.comment(f"Nothing was pushed; the local worktree is kept. Run folder: `{folder}` "
                                           f"(`agent-kit log {n}`). Check the quoted text (ticket, comment, log or code), then run `agent-kit run --ticket "
                                           f"{n}` or set `{labels['ready']}` again: it starts fresh.\n\n"
                                           f"{summary.ticket_md(run.s, self.cfg)}\n{followup.MARKER}"))
        except RuntimeError as err:
            log(f"{key}: could not report the stop on issue #{n} ({str(err)[:200]})")
        run.set(needs_human={"ts": int(time.time()), "reason": reason, "url": url})
        log(f"{key}: {reason}; nothing pushed, labelled {labels['needs_human']}")

    def _restart(self, run, why=None, was="abandoned"):
        """An abandoned ticket (or one stopped by a reported injection: was) labelled ready again starts fresh: the old attempt moves to `previous`, a new branch
        (<first branch>-<attempt>: the old one may still be on the remote), no session, and a fresh allowance
        (an `overrides` entry: ticket_max and gate-fix rounds count from now)."""
        old = {k: v for k, v in run.s.items() if k not in RESTART_KEEPS}
        previous = (run["previous"] or []) + [old]
        first = previous[0].get("branch")
        run.reset(RESTART_KEEPS, previous=previous, branch=f"{first}-{len(previous) + 1}" if first else None,
                  overrides=(run["overrides"] or []) + [{"ts": int(time.time()), "was": was, "fix_rounds": 0}])
        log(f"{run['key']}: {why or 'abandoned PR ' + (old.get('pr') or '-')}; starting fresh (attempt {len(previous) + 1})")

    def _report_failure(self, run):
        """A failed run (no PR): the issue goes in-progress -> needs-human with a comment saying why and where the
        run folder is; state `failure_reported` records it. Only an open issue still labelled in-progress is
        touched (else it is marked skipped). A tracker error leaves it unreported: the next reconcile retries."""
        n, key, labels = run["number"], run["key"] or f"#{run['number']}", self.cfg["tracker"]["labels"]
        try:
            i = self.tr.get(n)
            if i["state"] != "OPEN" or labels["wip"] not in i["labels"]:
                why = "issue closed" if i["state"] != "OPEN" else f"issue not labelled {labels['wip']}"
                run.set(failure_reported={"ts": int(time.time()), "skipped": why})
                return
            reason = ((run["failure"] or {}).get("reason") or "unknown").strip()
            folder = os.path.relpath(run.dir, self.root)
            self.tr.set_status(n, "wip", "needs_human")
            url = self.tr.issue_comment(n, f"## Needs a human\n\nThe run for {key} failed before any change, so there is no "
                                     f"PR:\n\n```\n{reason[:2000]}\n```\n\nRun folder: `{folder}` (`agent-kit log {n}`). "
                                     f"Fix the cause, then run `agent-kit run --ticket {n}` or set `{labels['ready']}` "
                                     f"again.\n\n{summary.ticket_md(run.s, self.cfg)}\n{followup.MARKER}")
        except RuntimeError as e:
            log(f"{key}: could not report the failure on issue #{n} ({str(e)[:200]}); reconcile retries")
            return
        run.set(failure_reported={"ts": int(time.time()), "url": url})
        log(f"{key}: labelled {labels['needs_human']}, reason posted on issue #{n}")

    # --- blocking questions (loop.questions) --------------------------------
    def _impl_schema(self, run):
        q = self.cfg["loop"]["questions"]
        return IMPL_Q_SCHEMA if q["enabled"] and (run["question_rounds"] or 0) < q["max_rounds"] else IMPL_SCHEMA

    def _ask(self, run, issue, impl):
        """The implementer returned questions: post them on the issue, label needs_human, status questions.
        The worktree and session stay; no PR. True when asked."""
        q, n = self.cfg["loop"]["questions"], issue["number"]
        items = (impl or {}).get("questions") or []
        rnd = (run["question_rounds"] or 0) + 1
        if not items or not q["enabled"] or rnd > q["max_rounds"]:
            return False
        url = self.tr.issue_comment(n, questions.comment(issue["key"], n, rnd, items))
        self.tr.set_status(n, "wip", "needs_human")
        run.set(status="questions", question_rounds=rnd, url=issue.get("url") or run["url"],
                questions=(run["questions"] or []) + [_stamped({"round": rnd, "items": items, "answers": None, "url": url})])
        log(f"{issue['key']}: {len(items)} question(s) posted on issue #{n} (round {rnd}); "
            "the ticket waits for your answer, the loop goes on")
        if q.get("default_after_hours") and not questions.default_reply(items):
            log(f"{issue['key']}: no default after {q['default_after_hours']}h for round {rnd}: "
                "not every question has a recommended option, so it waits for your answer")
        return True

    def _answers(self, run):
        """Trusted replies to the last questions comment, [] while unanswered. With loop.questions.default_after_hours
        and no reply by then, the recommended options (the round is marked `defaulted`)."""
        got = questions.answers(self.tr.issue_comments(run["number"]), run["number"], run["question_rounds"],
                                self.cfg["pr"]["trusted_associations"], followup.MARKER)
        asked = (run["questions"] or [{}])[-1]
        default = None if got else questions.default_round(asked, self.cfg["loop"]["questions"].get("default_after_hours"),
                                                           time.time())
        if not default:
            return got
        log(f"{run['key']}: {questions.default_note(run['number'], default)} (round {asked.get('round')})")
        run.set(questions=run["questions"][:-1] + [{**asked, "defaulted": default}])
        return [default["reply"]]

    def _resume_answered(self, run, ws, issue, impl_prompt, replies):
        """Continue the implement session with the answers (a fresh session with them if the resume fails)."""
        q, n, rnd = self.cfg["loop"]["questions"], issue["number"], run["question_rounds"]
        asked = run["questions"]
        asked[-1] = {**asked[-1], "answers": replies, "answered_ts": int(time.time())}
        run.set(questions=asked)
        self.tr.set_status(n, "needs_human", "wip")
        text = questions.qa(asked[-1]["items"], replies, defaulted=asked[-1].get("defaulted"))
        log(f"{issue['key']}: answer found on issue #{n}; continuing the implement session")
        more = ("If a new blocking question comes up, you may ask again in `questions`; otherwise leave it empty."
                if rnd < q["max_rounds"] else
                "Do not ask again: decide yourself, say so in `concerns` and leave `questions` empty.")
        schema = self._impl_schema(run)
        try:
            return self._impl(run, ws, prompt("answer", number=n, key=issue["key"], qa=untrusted.wrap("answers", text), more=more),
                              f"answer:{rnd}", resume=run["session"], schema=schema, budget="implement")
        except llm.LLMError as e:
            log(f"{issue['key']}: resuming session {run['session']} failed ({str(e)[:200]}); starting a fresh one")
            return self._impl(run, ws, f"{impl_prompt}\n\n# Answers to your earlier questions\n\n{untrusted.wrap('answers', text)}\n\n{more}",
                              f"answer-fresh:{rnd}", schema=schema)

    # --- plan-first (loop.plan_first) ----------------------------------------
    def _size(self, issue):
        """(S|M|L, source) of a ticket (plan.size with this config)."""
        return plan.size(issue.get("labels"), issue.get("body"), self.cfg["loop"], self.cfg["refine"]["criteria_heading"])

    def _plan_answers(self, run):
        """Trusted replies to the last plan comment, [] while unanswered (no default: a plan waits for a human)."""
        return plan.answers(self.tr.issue_comments(run["number"]), run["number"], run["plan_rounds"],
                            self.cfg["pr"]["trusted_associations"], followup.MARKER)

    def _plan_post(self, run, x, feedback=""):
        """One lean read-only plan call (round plan_rounds + 1), posted on the issue for approval: status plan,
        label needs_human. The previous plan and the human's feedback go in when it plans again. A round already
        on the issue (the run died after posting it) is recorded as it is: no second call, no second comment."""
        c, issue, ws = self.cfg, x["issue"], x["ws"]
        n, rnd = issue["number"], (run["plan_rounds"] or 0) + 1
        body = plan.posted(self.tr.issue_comments(n), n, rnd)
        if body:
            log(f"{issue['key']}: plan round {rnd} is already on issue #{n}; recording it")
            return self._plan_posted(run, issue, rnd, body, None)
        more = ""
        if rnd > 1:
            more = (f"\n## Your previous plan\n{untrusted.wrap('plan', run['plans'][-1]['plan'])}\n\n"
                    f"## The human's feedback on it\n{untrusted.wrap('feedback', feedback or '(none)')}\n"
                    "Plan again with the feedback.\n")
        text = prompt("plan", key=issue["key"], number=n, ticket=untrusted.ticket(issue["title"], issue.get("body") or ""),
                      context=untrusted.wrap("context", x["ctx"]), feedback=more)
        step = "plan" if rnd == 1 else f"plan:{rnd}"
        res, _ = self._llm(run, text, cwd=ws, step=step, budget_key="plan", model=c["models"]["plan"], schema=plan.SCHEMA,
                           lean=True, system=untrusted.PREAMBLE, tools=plan.TOOLS, timeout=c["loop"]["timeout_seconds"],
                           env=agentenv.agent_env(c, self.environ))
        self._injected(run, step, res)
        body = (res.get("plan") or "").strip()
        if not body:
            raise RuntimeError(f"{step}: the plan session returned no plan")
        self._plan_posted(run, issue, rnd, body, self.tr.issue_comment(n, plan.comment(issue["key"], n, rnd, body)))

    def _plan_posted(self, run, issue, rnd, body, url):
        n = issue["number"]
        self.tr.set_status(n, "wip", "needs_human")
        run.set(status="plan", plan_rounds=rnd, url=issue.get("url") or run["url"],
                plans=(run["plans"] or []) + [_stamped({"round": rnd, "plan": body, "url": url, "answers": None})])
        log(f"{issue['key']}: plan posted on issue #{n} (round {rnd}); the ticket waits for approval, the loop goes on")

    def _plan_decide(self, run, x):
        """The plan's answer: approved (or a change after loop.questions.max_rounds plans) saves plan.md and
        returns True; a change plans again (False)."""
        n, replies = x["issue"]["number"], x["plan_answers"]
        decision, notes = plan.verdict(replies)
        last = run["plan_rounds"] >= self.cfg["loop"]["questions"]["max_rounds"]
        plans = run["plans"]
        plans[-1] = {**plans[-1], "answers": replies, "verdict": decision, "answered_ts": int(time.time())}
        run.set(plans=plans)
        self.tr.set_status(n, "needs_human", "wip")
        if decision == "change" and not last:
            log(f"{x['issue']['key']}: plan change asked on issue #{n}; planning again")
            self._plan_post(run, x, notes)
            return False
        if decision == "change":
            log(f"{x['issue']['key']}: plan change asked after {run['plan_rounds']} round(s); implementing with the feedback")
        write_atomic(run.dir / "plan.md", plans[-1]["plan"] + "\n" + (f"\n## The human's notes\n\n{notes}\n" if notes else ""))
        run.set(plan_approved=True)
        return True

    def _plan_prompt(self, run, impl_prompt):
        """The implement prompt with the approved plan (.agent/runs/<n>/plan.md)."""
        return (f"{impl_prompt}\n\n# Approved plan\n\nA human approved this plan on the issue: follow it; where the "
                f"code shows it is wrong, say so in `concerns`.\n\n{untrusted.wrap('plan', (run.dir / 'plan.md').read_text())}\n")

    def _fix(self, run, ws, text, step, rnd, last, kind):
        """A resumed fix round; the last allowed one (rnd == last) may use models.escalate, once per ticket."""
        model = fix_model(self.cfg, rnd, last)
        since = spend.override_baseline(run.s)["since"] or 0
        if model != self.cfg["models"]["implement"] and any((e.get("ts") or 0) >= since for e in run["escalations"] or []):
            log(f"escalate: {step} stays on {self.cfg['models']['implement']} (this ticket escalated once already)")
            model = self.cfg["models"]["implement"]
        if model != self.cfg["models"]["implement"]:
            esc = _stamped({"step": step, "round": rnd, "model": model,
                            "reason": f"last {kind} round ({rnd} of {last})"})
            run.set(escalations=(run["escalations"] or []) + [esc])
            log(f"escalate: {step} uses {model} ({esc['reason']})")
        self._impl(run, ws, text, step, resume=run["session"], model=model)

    def _tdd(self, run, ws, rv, block):
        """Red/green check; a result that does not prove the change becomes a blocking finding on rv."""
        res = tdd.check(self.cfg, ws, self.upstream, _pathspec_excludes(self.cfg["review"]["exclude"]))
        run.set(tdd=res, tdd_checks=(run["tdd_checks"] or []) + ([_stamped(res)] if res else []))
        if not res:
            return
        log(f"tdd: {res['status'].upper()} ({res['reason']}"
            + (f"; {len(res['files'])} test file(s), gate {res['gate']}" if res["files"] else "") + f", {res['secs']}s)")
        f = tdd.finding(res)
        if f:
            rv["findings"] = (rv.get("findings") or []) + [f]
            rv["pass"] = False
            block.append(f)
            run.set(reviews=(run["reviews"] or [])[:-1] + [rv])

    def _checks_refused(self, run, issue, rnd):
        """Before implement and after gates: a failure (no fix rounds) when the allowlist refuses a `Check:` command;
        recorded, never run."""
        bad = [(c, w) for c, w in self._checks_of(issue, "checks") if w]
        if not bad:
            return None
        rows = [_stamped({"round": rnd, "cmd": c, "status": checks.REFUSED, "reason": w, "base": None, "branch": None})
                for c, w in bad]
        run.set(checks=(run["checks"] or []) + rows)
        for r in rows:
            log(checks.log_line(r))
        return checks.refused(bad)

    def _checks(self, run, ws, issue, rv, block, rnd):
        """The ticket's `Check:` commands at base and on the branch (checks.prove); one not proving the change becomes
        a blocking finding on rv, like the red/green check. Stamped rows in state.json `checks`."""
        cmds = [c for c, _ in self._checks_of(issue, "checks")]
        if not cmds:
            return
        res = checks.prove(self.cfg, ws, self.upstream, cmds, self.check_base, self.environ)
        run.set(checks=(run["checks"] or []) + [_stamped({"round": rnd, **r}) for r in res])
        found = []
        for r in res:
            log(checks.log_line(r))
            f = checks.finding(r)
            if f:
                found.append(f)
        if found:
            rv["findings"] = (rv.get("findings") or []) + found
            rv["pass"] = False
            block.extend(found)
            run.set(reviews=(run["reviews"] or [])[:-1] + [rv])

    def _gate_rounds(self, run, ws, key):
        """Gates, then resumed fix rounds while they fail: up to loop.max_fix_rounds in this pass and what is left of
        loop.max_fix_rounds_ticket (state.json fix_rounds counts every pass). Returns the last report."""
        c = self.cfg
        rep = self._gates(ws)
        fix_round = 0
        last = min(c["loop"]["max_fix_rounds"], self._fix_rounds_left(run))
        _keep_gate_failure(run, rep, fix_round)
        while not rep["ok"] and fix_round < last:
            fix_round += 1
            run.set(fix_rounds=(run["fix_rounds"] or 0) + 1)
            details = untrusted.wrap("gate-output", gates.render({"results": [r for r in rep["results"] if not r["ok"]]}))
            self._fix(run, ws, prompt("fix", key=key, reason="These gates fail:", details=details),
                      f"fix-gates:{fix_round}", fix_round, last, "gate-fix")
            rep = self._gates(ws)
            _keep_gate_failure(run, rep, fix_round)
        run.set(gates=rep)
        return rep

    def _fix_rounds_left(self, run):
        """Gate-fix rounds left of loop.max_fix_rounds_ticket (counted from your last `agent-kit address` override)."""
        return spend.fix_rounds_left(run.s, self.cfg["loop"]["max_fix_rounds_ticket"])

    def _fix_rounds_note(self, run):
        """Added to a "gates still failing" reason when the ticket's gate-fix rounds are used up; else ""."""
        if self._fix_rounds_left(run):
            return ""
        return f"; this ticket's gate-fix rounds are used up (loop.max_fix_rounds_ticket: {self.cfg['loop']['max_fix_rounds_ticket']})"

    def _quality_rounds(self, run, ws, issue):
        c, key = self.cfg, issue["key"]
        review_round = 0
        run.set(fix_rounds=run["fix_rounds"] or 0)
        while True:
            failure = self._changes_protected(run, ws, issue)
            if failure:
                return failure
            rep = self._gate_rounds(run, ws, key)
            if not rep["ok"]:
                return {"reason": "gates still failing after fix rounds" + self._fix_rounds_note(run),
                        "details": gates.render(rep)}
            failure = self._changes_protected(run, ws, issue) or self._checks_refused(run, issue, review_round)
            if failure:
                return failure
            self._commit(ws, f"{key}: {issue['title'].split(':', 1)[-1].strip()}" if review_round == 0
                         else f"{key}: address review round {review_round}")
            rv, block, unmet = self._review(run, ws, issue)
            self._tdd(run, ws, rv, block)
            self._checks(run, ws, issue, rv, block, review_round)
            if rv["pass"]:
                return None
            if review_round >= c["loop"]["max_review_rounds"]:
                return {"reason": "review still failing after fix rounds",
                        "details": "\n\n".join(x for x in (_findings_md(block, unmet), report.disputed_md(report.disputed_all(run["reviews"]))) if x)}
            review_round += 1
            run.set(status=f"{FIXING_REVIEW}{review_round}")
            self._fix(run, ws, prompt("fix", key=key, reason="Code review found problems:",
                                      details=untrusted.wrap("findings", _findings_md(block, unmet))),
                      f"fix-review:{review_round}", review_round, c["loop"]["max_review_rounds"], "review-fix")

    def _ship_item(self, run, ws, issue, failure):
        """A tracker that keeps tickets in a repo file (Markdown) gets the item's final status committed on the
        ticket branch, so merging the PR marks it done; its hash lets the protected-files check pass this change."""
        f = self.tr.shipped_file
        if not f:
            return
        p = Path(ws) / f
        p.write_text(self.tr.ship_text(p.read_text() if p.exists() else "", issue["number"], failure))
        sh(["git", "add", "--", f], cwd=ws)
        if sh(["git", "diff", "--cached", "--quiet"], cwd=ws, check=False).returncode:
            sh(["git", "commit", "-q", "-m", f"{self.tr.key(issue)}: {'needs a human' if failure else 'done'} in {f}"], cwd=ws)
        run.set(backlog_ship=_sha256(p))
        log(f"{self.tr.key(issue)}: {f} updated on the branch")

    def _ship(self, run, ws, issue, impl, failure):
        c, n, key = self.cfg, issue["number"], issue["key"]
        self._commit(ws, f"{key}: work in progress")
        lessons = list(impl.get("lessons") or [])
        reviews = run["reviews"] or []
        if not failure:
            numstat = out(["git", "diff", "--numstat", f"{self.upstream}...HEAD", "--", ".",
                           *_pathspec_excludes(c["review"]["exclude"])], cwd=ws)
            files = "\n".join(f"- `{p}` (+{a} -{d})" for a, d, p in
                              (l.split("\t") for l in numstat.splitlines() if l.count("\t") == 2))
            kb.write_ticket(c, ws, key, issue["title"].split(":", 1)[-1].strip(), n, impl["summary"], files,
                            inbox.ticket_lessons(c, lessons, self.environ))
            items = [{"kind": "gotcha", "text": l, "key": key, "step": "implement"} for l in lessons]
            for i, rv in enumerate(reviews, 1):
                items += [{"kind": x["kind"], "text": x["text"], "key": key, "step": f"review-{i}"}
                          for x in rv.get("lessons", [])]
            run.set(lessons=inbox.learn(c, ws, items, environ=self.environ))
            self._commit(ws, f"{key}: update knowledge base")  # the ticket note and inbox lessons only
            log("kb: ticket note written")
        self._ship_item(run, ws, issue, failure)
        with self._git_lock():
            sh(["git", "push", "-u", self.remote, run["branch"]], cwd=ws)
        body = self._pr_body(issue, impl, run, failure)
        bf = run.dir / "pr.md"
        write_atomic(bf, body)
        pr = self.forge.find_pr(run["branch"])
        if pr and pr["state"] == "OPEN":
            self.forge.edit_pr_body(pr["number"], bf)
            url = pr["url"]
        else:
            url = self.forge.create_pr(self.base, run["branch"], issue["title"], bf,
                                    draft=bool(failure) and c["pr"]["draft_on_fail"])
        run.set(pr=url, status="needs_human" if failure else "pr_open", failure=failure)
        if failure:  # the PR body says why ("Needs a human")
            try:
                self.tr.set_status(n, "wip", "needs_human")
            except RuntimeError as e:
                log(f"{key}: could not label issue #{n} {c['tracker']['labels']['needs_human']}: {str(e)[:200]}")
        cost = llm.cost_summary(run.cost_log) or {}
        log(f"{key}: {'DRAFT PR (needs you)' if failure else 'PR ready for review'}: {url}")
        log("cost: " + ", ".join(f"{k} ${v['usd']:.2f}/{v['calls']}x" for k, v in cost.items())
            + f" | total {spend.against_cap(run.s, run.cost_log, c, sum(v['usd'] for v in cost.values()))}")
        return not failure

    def _pr_body(self, issue, impl, run, failure):
        c = self.cfg
        state = {**run.s, "number": issue["number"], "key": issue.get("key"),
                 "status": "needs_human" if failure else "pr_open", "failure": failure}
        parts = [self.tr.pr_ref(issue), "", summary.ticket_md(state, c).rstrip(), ""]
        secs = {s["heading"].strip().lstrip("#").strip().lower(): s["body"] for s in impl.get("pr_sections", [])}
        rows = checks.last(run["checks"])
        evidence = "\n".join(checks.evidence_lines(rows))
        for h in c["pr"]["sections"]:
            text = secs.get(h.lower(), impl.get("summary", "") if h.lower() == "summary" else "-")
            if h.lower() == "evidence" and evidence:  # script lines first, then the agent's own evidence
                text, evidence = evidence + ("" if text == "-" else "\n\n" + text), ""
            parts += [f"## {h}", "", text, ""]
        if evidence:  # pr.sections has no Evidence: the check results get their own
            parts += ["## Evidence", "", evidence, ""]
        rep = run["gates"]
        lines = [f"- {'pass' if r['ok'] else 'FAIL'}: {r['name']}" for r in (rep or {}).get("results", [])]
        if run["tdd"]:
            lines.append(f"- {tdd.line(run['tdd'])}")
        if checks.gates_line(rows):
            lines.append(f"- {checks.gates_line(rows)}")
        if lines:
            parts += ["## Gates", "", "\n".join(lines), ""]
        reviews = run["reviews"] or []
        if c["pr"]["include_review"] and reviews and reviews[-1].get("protected"):
            parts += ["## Automated review", "", f"Automated review not run: {protect.ISSUE} (see Needs a human).", ""]
        elif c["pr"]["include_review"] and reviews and reviews[-1].get("skipped"):
            parts += ["## Automated review", "", f"Automated review skipped: {reviews[-1]['skipped']}"
                      + ("" if reviews[-1].get("pass", True) else "; failed by the red/green check"), ""]
        elif c["pr"]["include_review"] and reviews:
            last = reviews[-1]
            plan = last.get("plan")
            minor = [f for f in last["findings"] if f["severity"] not in c["review"]["block_on"]]
            parts += ["## Automated review", "",
                      f"{'Passed' if last.get('pass') else 'Not passed'} after {len(reviews)} round(s)"
                      + (f", reviewed by {plan['model']} ({plan['reason']})." if plan else ".")]
            parts += perspectives.pr_lines(last)
            parts += [f"- [x] {x['criterion']}" if x["met"] else f"- [ ] {x['criterion']}" for x in last["criteria"]]
            if last.get("risky"):
                parts += ["", "Risky patterns checked:"] + [f"- `{riskscan.location(m)}` {m['pattern']}" for m in last["risky"]]
            block = report.blocking(last["findings"], c["review"]["block_on"])
            if block and not last.get("pass"):
                parts += ["", "Blocking findings left:"] + [
                    f"- [{f['severity']}] `{report.finding_at(f)}`: {f['issue']}" for f in block]
            if report.disputed_all(reviews):
                parts += ["", report.disputed_md(report.disputed_all(reviews))]
            if minor:
                parts += ["", "Minor findings left for you:"] + [
                    f"- {perspectives.tag(f)}`{report.finding_at(f)}`: {f['issue']}" + (f" (unproven {f['unproven']}: {report.UNPROVEN})" if f.get("unproven") else "")
                    for f in minor]
            parts.append("")
        concerns = [*(impl.get("concerns") or []),
                    *(f"{questions.default_note(issue['number'], q['defaulted'])} (round {q.get('round')})"
                      for q in run["questions"] or [] if q.get("defaulted"))]
        if concerns:
            parts += ["## Concerns", "", *[f"- {x}" for x in concerns], ""]
        if failure:
            parts += ["## Needs a human", "", failure["reason"], "", failure.get("details", ""), ""]
        return "\n".join(parts).rstrip() + "\n"

    def _refresh_status(self, run):
        """Keep the PR body's `## Status` current (summary.ticket_md) after a follow-up changed the run: when the
        section changed (against pr.md, the last body sent), the live body is read and only the section replaced;
        pr.md is updated after the edit. A tracker error is logged; the next change retries."""
        f = run.dir / "pr.md"
        if not run["pr"] or not f.exists():
            return
        md = summary.ticket_md(run.s, self.cfg)
        if summary.with_status(f.read_text(), md) == f.read_text():
            return
        tmp = run.dir / "pr.next.md"
        try:  # the live body: edits made on GitHub are kept, only the section is replaced
            write_atomic(tmp, summary.with_status(self.forge.pr_body(run["pr"]), md))
            self.forge.edit_pr_body(run["pr"], tmp)
            os.replace(tmp, f)
            log(f"{run['key']}: PR Status updated")
        except (RuntimeError, OSError) as e:
            tmp.unlink(missing_ok=True)
            log(f"{run['key']}: could not update the PR's Status ({one_line(e)[:200]}); the next change retries")

    # --- after the PR is open: review comments and CI ---------------------
    def address(self, run):
        """One follow-up pass over a run's open PR: new review comments, then failed CI on the head SHA.
        Every decision is a row in state.json "polls". No LLM call when nothing is new."""
        c = self.cfg
        new = followup.new_comments(self.forge.pr_review_comments(run["pr"]), run["handled_comments"],
                                    c["pr"]["trusted_associations"])
        ci = self.forge.pr_checks(run["pr"])
        dec = followup.ci_decision(ci["checks"], ci["sha"], run["handled_ci"], run["ci_rounds"] or 0,
                                  c["loop"]["max_ci_rounds"])
        note = "nothing new" if not new and dec["action"] in ("none", "handled") else ""
        self._poll(run, comments=len(new), ci=dec["action"], sha=ci["sha"], note=note or dec["reason"])
        pushed = self._triage(run, new) if new else False
        if run["status"] == "needs_human":
            return
        if pushed:  # CI runs again on the new head: next poll
            return
        if dec["action"] == "limit":
            self._needs_human(run, dec["reason"], followup.check_lines(dec["failed"]))
        elif dec["action"] == "fix":  # after a push CI runs again on the new head: next poll
            self._fix_ci(run, ci, dec)
        elif not new and c["merge"]["policy"] == "auto" and run["status"] == "pr_open":
            return self._auto_merge(run, ci, dec)

    def _auto_merge(self, run, ci, dec):
        """merge.policy "auto": merge the PR when the script decides it is ready (no LLM). Returns True when
        merged; reconcile then labels the issue done. A conflict needs a human; a failed merge is retried
        on the next poll."""
        c = self.cfg
        md = followup.merge_decision(self.forge.pr_merge_info(run["pr"]), dec["action"], ci["checks"],
                                     c["merge"]["require_checks"])
        if md["action"] == "merge" and not c["merge"]["allow_unprotected"]:  # read only when it would merge
            p = self.forge.base_protection(c["branch"]["base"])
            if followup.unprotected_reason(p):
                md = {"action": "wait", "reason": followup.unprotected_reason(p)}
                if p["warning"]:
                    log(f"{run['key']}: auto-merge: {p['warning']}")
        row = {"ts": int(time.time()), "sha": ci["sha"], "action": md["action"], "reason": md["reason"]}
        if md["action"] == "conflict":
            self._merge_row(run, row)
            self._needs_human(run, md["reason"], "Rebase or merge the base branch into the PR, then merge it.")
            return False
        if md["action"] == "wait":
            if (run["merges"] or [{}])[-1].get("reason") != md["reason"]:  # one row per new reason
                self._merge_row(run, row)
            return False
        try:
            self.forge.merge_pr(run["pr"], c["merge"]["method"], ci["sha"])
        except RuntimeError as e:
            self._merge_row(run, {**row, "action": "error", "reason": str(e)[:300]})
            return False
        self._merge_row(run, {**row, "action": "merged", "reason": f"{c['merge']['method']}: {md['reason']}"})
        return True

    def _merge_row(self, run, row):
        run.set(merges=((run["merges"] or []) + [row])[-POLLS_KEPT:])
        log(f"{run['key']}: auto-merge: {row['action']} ({row['reason']})")

    def follow_up(self):
        """One address() pass per run whose PR is open; needs_human runs wait for you. An error on one PR
        is recorded and logged, and the others are still polled. True when a PR was merged (merge.policy auto)."""
        merged = False
        for r in all_runs(self.cfg):
            if self.run_capped:  # budget_usd.run_max: the others wait for the next run
                break
            if r["status"] in FOLLOWING:
                merged = self._address_safely(r) == "merged" or merged
        return merged

    def _address_safely(self, r):
        """address() under the ticket lock, with an error recorded as a poll row; one inside a fix makes the run
        needs_human. A run whose lock another process holds is skipped (a poll row says so)."""
        with self._ticket_lock(r, r["key"]) as busy:
            if busy:
                self._poll(r, comments=0, note=f"skipped: locked by pid {busy['pid']}")
                return False
            return self._address_unlocked(r)

    def _address_unlocked(self, r):
        try:
            return "merged" if self.address(r) else True
        except Injected as e:
            self._poll(r, error=str(e))
            if e.step.startswith("fix-"):
                _discard_uncommitted(r["ws"])  # the fix written under it
            again = ("" if e.step.startswith("fix-ci") else
                     "\n\nResolve or delete the comment it quotes before `agent-kit address`: triage reads it again.")
            self._needs_human_or_mark(r, str(e), e.details() + again)
            return False
        except spend.CapReached as e:
            self._poll(r, error=str(e))
            self.run_capped = self.run_capped or e.stop["cap"] == "run_max"
            if not (e.stop["cap"] == "run_max" and r["status"] == "pr_open"):  # run_max before a fix: next run polls it
                self._needs_human_or_mark(r, str(e))  # ticket_max, or inside a fix: a retry would hit the cap again
            return False
        except (RuntimeError, llm.LLMError) as e:
            err = str(e)[:500]
            self._poll(r, error=err)
            if str(r["status"]).startswith(FIXING_REVIEW):  # stopped inside a fix: don't leave the guard on
                self._needs_human_or_mark(r, f"follow-up failed: {err[:300]}")
            return False

    def _needs_human_or_mark(self, r, reason, details=""):
        """_needs_human; when the tracker fails too, at least status needs_human (polls skip it, the guard is off)."""
        try:
            self._needs_human(r, reason, details)
        except RuntimeError:
            r.set(status="needs_human", needs_human={"ts": int(time.time()), "reason": reason[:300]})

    def address_now(self, number):
        """`agent-kit address <n>`: one pass now. On a needs_human run it is your override: label back to
        in-progress, round limits reset, status pr_open; ticket_max, max_fix_rounds_ticket and the one escalation
        count again from now (spend.override_baseline). Returns an exit code."""
        if self._refused():
            return 2
        r = Run(self.cfg, number)
        if r["status"] not in (*FOLLOWING, "needs_human") or not r["pr"]:
            log(f"#{number}: no open PR to address (status {r['status'] or 'unknown'})")
            return 1
        if r["status"] == "needs_human":
            self.tr.set_status(number, "needs_human", "wip")
            over = {"ts": int(time.time()), "was": "needs_human", "ci_rounds": r["ci_rounds"],
                    "comment_rounds": r["comment_rounds"], "fix_rounds": r["fix_rounds"] or 0,  # fresh allowance
                    "was_cap": r["cap"]}
            r.set(status="pr_open", ci_rounds=0, comment_rounds=0, cap=None, failure=None, overrides=(r["overrides"] or []) + [over],
                  handled_ci=(r["handled_ci"] or [])[:-1])  # the last failure may be retried
            log(f"{r['key']}: needs_human overridden by you: round limits reset for this pass")
            self._refresh_status(r)
        res = self._address_safely(r)
        if res == "merged":
            self.reconcile()
        return 0 if res else 2

    def _needs_human(self, run, reason, details=""):
        """Stop following this PR: label the issue, say why on the PR, status needs_human (polls skip it)."""
        self.tr.set_status(run["number"], None, "needs_human")
        block = summary.ticket_md({**run.s, "status": "needs_human", "needs_human": {"reason": reason}}, self.cfg)
        url = self.forge.comment(run["pr"], f"## Needs a human\n\n{reason}\n\n{details}".rstrip()
                              + f"\n\n{block}\n{followup.MARKER}")
        run.set(status="needs_human", needs_human={"ts": int(time.time()), "reason": reason, "url": url})
        self._refresh_status(run)
        log(f"{run['key']}: needs a human: {reason}")

    def _fix_ci(self, run, ci, dec):
        """Failed checks on the head SHA -> one fix round with their compacted logs. The SHA is handled
        before the fix, so a restart never fixes the same failure twice."""
        rnd = (run["ci_rounds"] or 0) + 1
        run.set(ci_rounds=rnd, handled_ci=(run["handled_ci"] or []) + [ci["sha"]])
        logs = [untrusted.wrap("ci-log", compact(self.forge.failed_log(rid)), run=rid) for rid in ci["failed_runs"]]
        details = "\n\n".join(logs) or untrusted.wrap("ci-log", followup.check_lines(dec["failed"]))
        names = untrusted.wrap("ci-log", ", ".join(x["name"] for x in dec["failed"]))  # job names come from the PR
        self._follow_fix(run, "ci", f"CI fails on {ci['sha'][:7]} in these checks:\n{names}\n\nTheir logs:",
                         details, rnd, self.cfg["loop"]["max_ci_rounds"], "fix CI", sha=ci["sha"])

    def _triage(self, run, new):
        """One lean, cheap call decides fix|reply|ignore per comment; reply drafts go to replies.md
        (and to the PR only when pr.post_replies). A comment the call leaves out counts as ignore."""
        c = self.cfg
        text = prompt("triage", key=run["key"], ticket=untrusted.ticket(run["title"], ""),
                      comments=untrusted.comments(new, followup.render))
        res, _ = self._llm(run, text, cwd=run["ws"], step="triage", budget_key="triage", model=c["models"]["triage"],
                           schema=TRIAGE_SCHEMA, lean=True, system=prompt("triage-system"), tools="",
                           timeout=c["loop"]["timeout_seconds"], env=agentenv.agent_env(c, self.environ))
        self._injected(run, "triage", res)  # before any reply or fix
        ts = int(time.time())
        got = {d["id"]: d for d in res["comments"]}
        rows = [{**got.get(x["id"], {"id": x["id"], "action": "ignore", "reason": "no decision from triage",
                                     "reply_draft": ""}), "ts": ts} for x in new]
        for r in rows:
            log(f"{run['key']}: triage #{r['id']}: {r['action']} ({r['reason']})")
        run.set(triage=(run["triage"] or []) + rows)
        by_id = {x["id"]: x for x in new}
        replies = [(by_id[r["id"]], r["reply_draft"]) for r in rows if r["reply_draft"].strip()]
        if replies:
            with (run.dir / "replies.md").open("a") as f:
                f.write("".join(followup.reply_md(x, d) for x, d in replies))
            if c["pr"]["post_replies"]:
                for x, d in replies:
                    self._post_reply(run, x, d)
        done = [r["id"] for r in rows if r["action"] != "fix"]
        run.set(handled_comments=(run["handled_comments"] or []) + done)
        fixes = [by_id[r["id"]] for r in rows if r["action"] == "fix"]
        if fixes and (run["comment_rounds"] or 0) >= c["loop"]["max_comment_rounds"]:
            self._needs_human(run, f"comment fix rounds used: {run['comment_rounds']} of {c['loop']['max_comment_rounds']}",
                              "Comments left to address:\n\n" + "\n\n".join(map(followup.render, fixes)))
        elif fixes:
            rnd = (run["comment_rounds"] or 0) + 1
            run.set(comment_rounds=rnd)
            res = self._follow_fix(run, "comments", "Review comments on its PR ask for these changes:",
                                   untrusted.comments(fixes, followup.render), rnd, c["loop"]["max_comment_rounds"],
                                   "address review", ids=[x["id"] for x in fixes])
            if res == "pushed":
                run.set(handled_comments=run["handled_comments"] + [x["id"] for x in fixes])
            return res == "pushed"
        return False

    def _follow_fix(self, run, kind, reason, details, rnd, last, msg, **what):
        """A fix after the PR is open: resumed session (a fresh one if the resume fails), gates with their fix
        rounds, commit, push. The guard is on while it runs (status fixing-review-<kind>). Returns the result."""
        key, ws, step = run["key"], Path(run["ws"]), f"fix-{kind}:{rnd}"
        row = {"ts": int(time.time()), "kind": kind, "round": rnd, "step": step, "fresh_session": False, **what}
        run.set(status=f"{FIXING_REVIEW}{kind}")
        log(f"{key}: {kind} fix round {rnd} of {last}")
        try:
            self._fix(run, ws, prompt("fix", key=key, reason=reason, details=details), step, rnd, last, f"{kind}-fix")
        except llm.LLMError as e:
            if not run["session"]:
                raise
            log(f"{key}: resuming session {run['session']} failed ({str(e)[:200]}); starting a fresh one")
            row["fresh_session"] = True
            issue = self.tr.get(run["number"])
            intro = (f"Ticket {key}:\n{untrusted.ticket(issue['title'], issue.get('body'))}\n\nThe branch already holds the "
                     f"work for it (see `git diff {self.upstream}...HEAD`); its PR is open.")
            run.set(session=None)
            self._fix(run, ws, prompt("fix", key=key, reason=f"{intro}\n\n{reason}", details=details),
                      step, rnd, last, f"{kind}-fix")
        rep = self._gate_rounds(run, ws, key)
        found = self._protected_findings(run, ws) if rep["ok"] else []
        head = out(["git", "rev-parse", "HEAD"], cwd=ws)
        if rep["ok"] and not found:
            self._commit(ws, f"{key}: {msg}")
        if not rep["ok"]:
            row["result"] = "gates failing"
        elif found:
            row["result"] = "changes protected files"
        elif out(["git", "rev-parse", "HEAD"], cwd=ws) == head:
            row["result"] = "no changes"
        else:
            with self._git_lock():
                sh(["git", "push", self.remote, run["branch"]], cwd=ws)
            row["result"], row["commit"] = "pushed", out(["git", "rev-parse", "--short", "HEAD"], cwd=ws)
        run.set(status="pr_open", follow_ups=(run["follow_ups"] or []) + [row])
        self._refresh_status(run)
        log(f"{key}: {step}: {row['result']}" + (f" {row['commit']}" if row.get("commit") else ""))
        if row["result"] == "gates failing":
            self._needs_human(run, f"gates still failing after {step} and its gate fix rounds{self._fix_rounds_note(run)}",
                              gates.render(rep))
        elif found:
            self._needs_human(run, f"{step} {protect.ISSUE}; nothing was pushed", _findings_md(found, []))
        elif row["result"] == "no changes":
            self._needs_human(run, f"{step} changed nothing", details)
        return row["result"]

    def _post_reply(self, run, x, draft):
        if x["kind"] == "inline":
            self.forge.reply(run["pr"], x.get("in_reply_to") or x["id"], f"{draft}\n\n{followup.MARKER}")
        else:
            self.forge.comment(run["pr"], f"{followup.quote(x['body'])}\n\n{draft}\n\n{followup.MARKER}")

    def _poll(self, run, **row):
        row = {"ts": int(time.time()), **row}
        run.set(polls=((run["polls"] or []) + [row])[-POLLS_KEPT:], poll_count=(run["poll_count"] or 0) + 1)
        log(f"{run['key']}: poll: {followup.poll_text(row)}")

    # --- the loop ----------------------------------------------------------
    def _refused(self):
        why = (allowlist.refusal(self.cfg) or agentenv.env_error(self.cfg, self.environ)
               or hooks.guard_refusal(self.cfg, self.root, self.user_settings))
        if why:
            log(f"refusing to start: {why}")
        return bool(why)

    def run(self, ticket=None, wait=False, max_tickets=None, dry=False):
        if dry:
            log(allowlist.render(self.cfg))
            log(agentenv.stripped_line(self.cfg, self.environ))
            log(f"trust: {trust.line(self.cfg)}")
            log(f"protected: {protect.line(self.cfg, protect.tracked_files(self.cfg, self.root))}")
            log(f"spend: {spend.line(self.cfg)}")
        self.run_start = int(os.environ.get(spend.RUN_START_ENV) or time.time())
        code = None
        try:
            if not dry and self._refused():
                code = 2
                return code
            code = self._passes(ticket, wait, max_tickets, dry, retry=wait and not dry)
        except GaveUp:
            code = 1
        finally:  # every exit (an exception too, code None): what this run touched, once, from the parent only
            if not dry and not os.environ.get(parallel.CHILD_ENV):
                self._summarize(code)
        return code

    def _summarize(self, code):
        """The Done / Not done / Needs you block of the runs this `agent-kit run` touched (its parallel children
        included): logged, and kept with the exit code in runs.jsonl. Never raises: it must not hide why the run
        ended."""
        try:
            block = summary.build([r.s for r in all_runs(self.cfg) if summary.touched_since(r.s, self.run_start)])
        except Exception as e:  # a malformed state.json
            log(f"run summary failed: {one_line(e)[:200]}")
            return
        text = summary.render(block)
        if any(block.values()):
            log("run summary:")
            for line in text.splitlines():
                log("  " + line)
        else:
            log(f"run summary: {text}")
        append_jsonl(runs_dir(self.cfg) / RUNS_LOG, {"ts": self.run_start, "end": int(time.time()), "exit": code,
                                                     "scope": self.scope_spec, "summary": block})

    def status_block(self):
        """`agent-kit status`: the block since the last finished `agent-kit run` started (runs.jsonl), open items of
        any age; only the scope's runs with a scope."""
        rows = read_jsonl(runs_dir(self.cfg) / RUNS_LOG)
        since = rows[-1]["ts"] if rows else None
        return summary.render(summary.for_status([r.s for r in filter(self.in_scope, all_runs(self.cfg))], since))

    def _passes(self, ticket, wait, max_tickets, dry, retry):
        done = 0
        if self.scope and not ticket:
            log(f"scope: {self.scope_spec}")
        while True:
            if not dry and self._run_capped():
                return 2
            self._retrying("pass start (reconcile, issue list)", lambda: self._pass_start(ticket, dry), retry)
            if self._scoped(ticket, dry) and not self.scope_runs() and not self._retrying("candidates", self.candidates, retry):
                self._stopped(f"scope {self.scope_spec}: nothing left to do or to merge.")
                self._converge()
                return 0
            pending = self.waiting()
            if not ticket and len(pending) >= self.cfg["merge"]["max_open_prs"] and not dry:
                names = ", ".join(f"{r['key']} {r['pr']}" for r in pending)
                auto = self.cfg["merge"]["policy"] == "auto"
                if not wait:
                    log(f"paused: waiting for {'CI to merge' if auto else 'you to merge'} {names}. "
                        + ("Use --wait to poll and auto-merge (or agent-kit address <n>)." if auto
                           else "Run again after merging (or use --wait)."))
                    return 0
                log(f"waiting for merge: {names} (polling every {self.cfg['merge']['poll_seconds']}s, "
                    "LLM only for new comments or failed CI" + ("; auto-merge when green)" if auto else ")"))
                if not self.follow_up():  # merged: reconcile and go on without the sleep
                    self.sleep(self.cfg["merge"]["poll_seconds"])
                continue
            if max_tickets is not None and done >= max_tickets:
                return 0
            n = parallel.slots(self.cfg["loop"]["parallel"], self.cfg["merge"]["max_open_prs"], len(pending))
            n = n if max_tickets is None else min(n, max_tickets - done)
            if not ticket and not dry and n > 1:
                code, count = self._batch(n, retry)
                if not count and self._scope_wait(wait, ticket, dry):
                    continue
                if not count and self._run_capped():
                    return 2
                if not count:
                    self._stopped("nothing unblocked to do.")
                    return 0
                done += count
                if code:
                    return code
                continue
            issue = self._retrying("pick", lambda: self.pick(ticket, dry=dry), retry)
            if not issue and self._scope_wait(wait, ticket, dry):
                continue
            if not issue and not dry and self._run_capped():
                return 2
            if not issue:
                self._stopped("nothing unblocked to do.")
                return 0
            if self._scoped(ticket, dry):
                self._record_scope(issue["number"])
            ok = self.do_ticket(issue, dry=dry)
            done += 1
            if dry or ticket or not ok:
                return 0 if ok else 2

    def _select(self, n):
        """The parallel batch: ready candidates and parallel.select over them (refine checks included)."""
        self._screen()
        cands = self.candidates()
        locked = {x["number"]: h for x in cands for h in [parallel.holder(Run(self.cfg, x["number"]).dir / "lock")] if h}
        return cands, parallel.select(cands, n, locked, ready=lambda c: self.refine(c) and self._triaged(c))

    def _pass_start(self, ticket, dry):
        if not os.environ.get(parallel.CHILD_ENV):  # a parallel child: the parent reconciled
            self.reconcile()
            if not dry and not ticket:
                self.answered()
        self.tr.issues(refresh=True)

    def _retrying(self, what, fn, retry):
        """fn(); with --wait, a gh error (RuntimeError) is retried after each of RETRY_SECONDS. Every retry and the
        final give-up is logged and kept in .agent/runs/retries.jsonl; the give-up raises GaveUp (run exits 1).
        A spend cap or an LLM error is not retried: a retry would pay again."""
        if not retry:
            return fn()
        tries = len(RETRY_SECONDS) + 1
        for i, delay in enumerate([*RETRY_SECONDS, None], 1):
            try:
                return fn()
            except (spend.CapReached, llm.LLMError):
                raise
            except RuntimeError as e:
                err = one_line(e)[:300]
                row = {"ts": int(time.time()), "what": what, "try": i, "of": tries, "error": err,
                       "action": "gave_up" if delay is None else "retry", "sleep": delay}
                append_jsonl(runs_dir(self.cfg) / RETRIES_LOG, row)
                if delay is None:
                    log(f"{what}: gh error (try {i} of {tries}): {err}; giving up, run stopped")
                    raise GaveUp(err) from e
                log(f"{what}: gh error (try {i} of {tries}): {err}; retrying in {delay}s")
                self.sleep(delay)

    def _run_capped(self):
        """budget_usd.run_max reached: log it and the status; the run stops (no pick, poll or merge)."""
        most = self.cfg["budget_usd"]["run_max"]
        if most is None:
            return False
        stop = spend.allowance(0, 0.0, None, spend.run_spent(runs_dir(self.cfg), self.run_start), most)["stop"]
        if stop:
            self._stopped(f"run stopped: {spend.cap_text(stop)} (since this run started); raise it or run again")
        return bool(stop)

    def _child_env(self):
        """What a parallel child needs from this run: its start, so run_max counts the whole run."""
        return {spend.RUN_START_ENV: str(self.run_start)}

    def _scoped(self, ticket, dry):
        """A scope applies: set, and not a --ticket or --dry-run call."""
        return bool(self.scope) and not ticket and not dry

    def _scope_wait(self, wait, ticket, dry):
        """--wait with a scope and nothing to start now: one poll while an in-scope PR or question is open
        (E18-02 waits for E18-01's merge). False when there is nothing in scope to wait for."""
        open_ = self.scope_runs() if wait and self._scoped(ticket, dry) else []
        if not open_:
            return False
        log(f"scope: nothing to start now; waiting for {', '.join(r['key'] for r in open_)} "
            f"(polling every {self.cfg['merge']['poll_seconds']}s)")
        if not self.follow_up():
            self.sleep(self.cfg["merge"]["poll_seconds"])
        return True

    def _converge(self):
        """loop.converge: when every in-scope ticket is done, one lean call checks the acceptance criteria of the
        merged ones against their PR diffs (clipped) and the base checkout: each exists, is not a stub, is wired into a
        caller. Gaps become tickets with the refine label (duplicates of open tickets skipped). Once per scope and
        merged tickets (converge.jsonl); charged to the last merged ticket (step converge, its state `converge`).
        Never stops the loop: a failure is logged and kept, and retried by later scoped runs CONVERGE_TRIES times in
        all; an answer that reports injection, or no criteria, counts as checked."""
        c = self.cfg
        if not c["loop"]["converge"] or self.scope_left():
            return
        runs = sorted((r for r in all_runs(c) if self.in_scope(r) and r["status"] == "done" and r["pr"]),
                      key=lambda r: (r["merged"] or 0, r["number"]))
        if not runs:
            return
        spec, path = self.scope_spec, runs_dir(c) / CONVERGE_LOG
        row = {"ts": int(time.time()), "scope": spec, "key": converge.check_key(spec, [r["number"] for r in runs]),
               "tickets": [r["number"] for r in runs]}
        past = [x for x in read_jsonl(path) if x.get("key") == row["key"]]
        if any("error" not in x for x in past):
            log(f"converge: scope {spec}: already checked for {', '.join('#%d' % n for n in row['tickets'])}")
            return
        if len(past) >= CONVERGE_TRIES:
            log(f"converge: scope {spec}: gave up after {len(past)} failed checks (.agent/runs/{CONVERGE_LOG})")
            return
        last = runs[-1]
        try:
            done = [n for n, i in self.tr.issues().items() if self.tr.is_done(i) and scope.matches(self.scope, self.tr.key(i), n)]
            if (left := converge.unchecked(row["tickets"], done)):
                log(f"converge: not checked (done without a merged PR): {', '.join('#%d' % n for n in left)}")
            crit = converge.criteria_items([self.tr.get(r["number"]) for r in runs], c["refine"]["criteria_heading"])
            row["criteria"] = len(crit)
            if not crit:
                log(f"converge: scope {spec}: no acceptance criteria in the merged tickets; nothing to check")
                return
            diffs = {}
            for r in runs:
                try:
                    diffs[r["number"]] = self.forge.pr_diff(r["pr"])
                except RuntimeError as e:
                    diffs[r["number"]] = f"(diff not read: {one_line(e)[:200]})"
            text = converge.user_text(spec, crit, diffs)
            home = kbhome.home(c)
            res, _ = self._llm(last, text, cwd=str(home if home.exists() else self.root), step="converge",
                               budget_key="converge", model=c["models"]["converge"], schema=converge.SCHEMA, lean=True,
                               system=prompt("converge-system"), tools="Read,Grep,Glob",
                               timeout=c["loop"]["timeout_seconds"], env=agentenv.agent_env(c, self.environ))
            if untrusted.reported(res):
                row["injection"] = untrusted.reported(res)
                log(f"converge: {untrusted.INJECTION}, nothing created. Check: " + "; ".join(row["injection"])[:300])
                return
            if not converge.valid(res):
                raise ValueError("no criteria in the answer")
            self._gap_tickets(row, converge.gaps(res, crit), converge.unanswered(res, crit))
        except Exception as e:  # noqa: BLE001: the check must never stop the run that finished the scope
            row["error"] = one_line(e)[:500]
            log(f"converge: check failed ({row['error'][:200]}); a later scoped run tries again")
        finally:
            append_jsonl(path, row)
            last.set(converge=_stamped({k: v for k, v in row.items() if k != "ts"}))

    def _gap_tickets(self, row, gaps, unanswered):
        """The gap tickets of a convergence check, with the refine label; row gets gaps, created, duplicates."""
        label, issues = self.cfg["tracker"]["labels"]["refine"], dict(self.tr.issues())
        row.update(gaps=len(gaps), created=[], duplicates=[], unanswered=unanswered)
        for g in gaps:
            title, body = converge.gap_ticket(g, self.scope_spec)
            d = converge.duplicate(title, issues)
            if d is not None:
                row["duplicates"].append(d)
                log(f"converge: skip {title}: duplicate of #{d}")
                continue
            try:
                n = self.tr.create_issue(title, body, [label])
            except RuntimeError as e:
                row.setdefault("failed", []).append(title)
                log(f"converge: create failed ({one_line(e)[:200]}): {title}")
                continue
            issues[n] = {"number": n, "title": title, "state": "OPEN"}
            row["created"].append(n)
            log(f"converge: created #{n}: {title} [{label}]")
        met = row["criteria"] - len(gaps) - len(unanswered)
        log(f"converge: scope {self.scope_spec}: met {met} of {row['criteria']} criteria, {plural(len(gaps), 'gap')}"
            + (f"; not answered: {', '.join(unanswered)}" if unanswered else ""))

    def _record_scope(self, number):
        """state.json `scope`: the run was started by a scoped `run` (shown by `agent-kit log`)."""
        Run(self.cfg, number).set(scope=self.scope_spec)

    def answered(self):
        """Runs waiting on questions whose answer is now on the issue: continue each one (to its PR) while a PR
        slot (merge.max_open_prs) is free."""
        for r in all_runs(self.cfg):
            if r["status"] in WAITING and len(self.waiting()) < self.cfg["merge"]["max_open_prs"]:
                try:
                    if (self._answers if r["status"] == "questions" else self._plan_answers)(r):
                        self.do_ticket({**(i := self.tr.get(r["number"])), "key": self.tr.key(i)})
                except RuntimeError as e:
                    log(f"{r['key']}: checking answers failed: {str(e)[:300]}")

    def _batch(self, n, retry=False):
        """Up to n independent ready tickets at the same time, one `agent-kit run --ticket N` process each.
        This process prepares what the children would race on: the kb index (they only read it) and the
        worktrees (git config writes). Returns (exit code, tickets started)."""
        c = self.cfg
        cands, sel = self._retrying("parallel pick", lambda: self._select(n), retry)
        left = "; ".join(f"#{x['number']} {x['why']}" for x in sel["left"])
        if not sel["picked"]:
            log("parallel: nothing to start" + (f" ({left})" if left else ""))
            return 0, 0
        log(f"parallel: {', '.join('#%d' % x for x in sel['picked'])} in {n} slot(s)" + (f"; left out: {left}" if left else ""))
        for num in sel["picked"] if self.scope else ():
            self._record_scope(num)
        issues, ts = {x["number"]: x for x in cands}, int(time.time())
        row = {"ts": ts, "batch": sel["picked"], "slots": n, "left": sel["left"]}
        if len(sel["picked"]) == 1:  # nothing to run beside it: this process does it
            num = sel["picked"][0]
            Run(c, num).set(parallel=row)
            return (0 if self.do_ticket(issues[num]) else 2), 1
        where = self._kb_root()
        if kb.has_index(c, where):
            with self._kb_lock():
                kb.index(c, where).close()
        started, failed = [], False
        for num in sel["picked"]:
            run = Run(c, num)
            self._start_fresh(run)  # the child sees status queued: start it fresh here
            try:
                self.workspace(run, issues[num])
            except RuntimeError as e:  # this ticket only; the others still run
                failed = True
                run.set(**_ident(issues[num]), parallel={**row, "error": str(e)[:500]})
                log(f"parallel: #{num} not started: worktree setup failed: {str(e)[:300]}")
                continue
            run.set(**_ident(issues[num]), status="queued", parallel=row)
            started.append(num)
        try:
            res = parallel.run_children({num: self.child_cmd(num) for num in started}, cwd=str(self.root),
                                        env=self._child_env())
        except KeyboardInterrupt:
            log("parallel: interrupted; the children were stopped (`agent-kit run --ticket N` resumes one)")
            raise
        for num, r in sorted(res.items()):
            run = Run(c, num)
            run.set(parallel={**run["parallel"], **r})
            log(f"parallel: #{num} exited {r['exit']} after {r['secs']}s (status {run['status']})")
        return max(parallel.worst(res), 2 if failed else 0), len(sel["picked"])


class _StageRec:
    """stages.run_all's record of a ticket: state.json `stages`, the worktree head."""

    def __init__(self, run, x):
        self.run, self.x = run, x

    @property
    def rows(self):
        return self.run["stages"] or []

    @property
    def head(self):
        ws = self.x["ws"]
        return out(["git", "rev-parse", "HEAD"], cwd=ws).strip() if ws and Path(ws).exists() else None

    def record(self, row):
        self.run.set(stages=self.rows + [row])


class _Builtin(stages.Stage):
    def __init__(self, loop):
        self.loop = loop


class _Workspace(_Builtin):
    name = "workspace"

    def run(self, x):
        x["ws"] = self.loop.workspace(x["run"], x["issue"])
        self.loop._protect(x["run"], x["ws"], x["issue"])
        return stages.Result(stages.DONE)


class _Triage(_Builtin):
    """A fresh start (no session, no answers): the ticket's `Check:` lines before implement (Loop._check_stale)."""
    name, optional = "triage", True

    def run(self, x):
        run = x["run"]
        if x["fresh"] and not x["answers"] and not run["session"] and self.loop._check_stale(run, x["ws"], x["issue"]):
            return stages.Result(stages.REVIEW, "stale: labelled refine", owner="user")
        return stages.Result(stages.DONE)


class _Plan(_Builtin):
    """Plan-first (loop.plan_first): a ticket of a listed size gets a read-only plan posted for approval before
    implement; the approved plan goes into the implement prompt. Other sizes pass through."""
    name = "plan"

    def run(self, x):
        L, run, issue = self.loop, x["run"], x["issue"]
        if x["plan_answers"] and not L._plan_decide(run, x):
            return stages.Result(stages.REVIEW, "plan posted again on the issue", owner="user")
        if run["plan_approved"]:
            x["impl_prompt"] = L._plan_prompt(run, x["impl_prompt"])
            return stages.Result(stages.DONE)
        if run["session"] or x["answers"]:  # implemented before plan-first applied: nothing to plan
            return stages.Result(stages.DONE)
        lc = L.cfg["loop"]
        sz, src = L._size(issue)
        run.set(size={"size": sz, "source": src})
        if not plan.needs(lc, sz) and not run["plans"]:  # once planned, it stays plan-first (a label may change)
            return stages.Result(stages.DONE)
        L._plan_post(run, x)
        return stages.Result(stages.REVIEW, f"size {sz} ({src}): plan posted on the issue", owner="user")


class _Implement(_Builtin):
    name = "implement"

    def run(self, x):
        L, run, issue, ws = self.loop, x["run"], x["issue"], x["ws"]
        if x["answers"]:
            x["impl"] = L._resume_answered(run, ws, issue, x["impl_prompt"], x["answers"])
        elif run["session"] and L._has_changes(ws):
            log("resuming: existing changes and session found, skipping implement")
            x["impl"] = run["impl"]
        else:
            refused = L._checks_refused(run, issue, 0)
            if refused:  # no session spent on a ticket whose check can never run
                raise RuntimeError(f"{refused['reason']}. {refused['details']}")
            x["impl"] = L._impl(run, ws, x["impl_prompt"], "implement", schema=L._impl_schema(run))
        return stages.Result(stages.DONE)


class _Questions(_Builtin):
    name = "questions"

    def run(self, x):
        if self.loop._ask(x["run"], x["issue"], x["impl"]):
            return stages.Result(stages.REVIEW, "questions asked on the issue", owner="user")
        return stages.Result(stages.DONE)


class _Quality(_Builtin):
    """Gates, review, red/green and Check rounds (Loop._quality_rounds); resumable: a crash after it does not
    review the same head again."""
    name, resumable = "quality", True

    def run(self, x):
        if not self.loop._has_changes(x["ws"]):
            raise RuntimeError("implementer produced no changes")
        x["failure"] = self.loop._quality_rounds(x["run"], x["ws"], x["issue"])
        x["impl"] = x["run"]["impl"]
        f = x["failure"]
        return stages.Result(stages.BLOCKED, f["reason"], "user", f.get("details") or "", f) if f else stages.Result(stages.DONE)


class _Ship(_Builtin):
    name, final = "ship", True

    def run(self, x):
        x["shipped"] = self.loop._ship(x["run"], x["ws"], x["issue"], x["impl"], x["failure"])
        return stages.Result(stages.DONE) if x["shipped"] else stages.Result(stages.BLOCKED, (x["failure"] or {}).get("reason", ""), "user")


def undone_reason(labels, names, done, unmet, run_status, refine_reasons, untrusted=None):
    """Why an in-scope ticket was not done when a scoped run stops; None when it is done. names = tracker.labels;
    untrusted = the trust.py reason of a ready ticket."""
    if done:
        return None
    if run_status in FOLLOWING:
        return "PR open, not merged yet"
    if run_status == "needs_human":
        return "needs a human"
    if run_status == "questions":
        return "waiting for your answers"
    if run_status == "plan":
        return "waiting for your plan approval"
    if run_status and run_status not in ("done", "stale"):  # stale: the refine label says why
        return f"run status {run_status}"
    for k in ("needs_human", "refine", "wip"):
        if names[k] in labels:
            return f"labelled {names[k]}"
    if names["ready"] not in labels:
        return f"not labelled {names['ready']}"
    if untrusted:
        return untrusted
    if unmet:
        return "blocked by " + ", ".join(f"#{u}" for u in unmet)
    if refine_reasons:
        return "not ready: " + "; ".join(refine_reasons)
    return "ready"


def _ident(issue, key=None):
    """The issue fields every run records: key, title and url (summary.py links the issue)."""
    return {"key": key or issue["key"], "title": issue["title"], "url": issue.get("url")}


def _stamped(entry):
    """entry with the time it was recorded: `report --since` and `retro --since` count only newer state entries."""
    return {**entry, "ts": int(time.time())}


def _discard_uncommitted(ws):
    """Drop uncommitted changes and untracked files (not ignored ones) in a worktree."""
    if ws and Path(ws).exists():
        sh(["git", "reset", "-q", "--hard", "HEAD"], cwd=ws, check=False)
        sh(["git", "clean", "-q", "-fd"], cwd=ws, check=False)


def _stopped_by_injection(run):
    """The run stopped before its PR because a model reported injection (Loop._stop_injected)."""
    return run["status"] == "needs_human" and not run["pr"] and (run["failure"] or {}).get("kind") == untrusted.KIND


def _keep_gate_failure(run, rep, rnd):
    """Every failing gate report goes to state gate_failures for `agent-kit retro`: state gates keeps only the last."""
    if not rep["ok"]:
        failed = [r for r in rep["results"] if not r["ok"]]
        run.set(gate_failures=(run["gate_failures"] or []) + [_stamped({"round": rnd, "results": failed})])


def _findings_md(block, unmet):
    lines = [f"- unmet criterion: {x['criterion']} ({x['evidence']})" for x in unmet]
    lines += [f"- [{f['severity']}] `{report.finding_at(f)}`: "
              f"{f['issue']} -> fix: {f['fix']}" for f in block]
    return "\n".join(lines)


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest() if Path(path).exists() else None
