"""Issue trackers and the PR host. The loop reads tickets from a Tracker (GitHub issues, or a Markdown backlog
file) and runs pull requests on its forge (tracker.forge, GitHubForge over gh), so the two are independent.
"""
import json
import os
import re
import time
from abc import ABC, abstractmethod
from pathlib import Path
from urllib.parse import quote

from . import backlog, claims as claims_, config, trust
from .parallel import flock
from .util import log, out, read_json, sh, write_json

ISSUE_FIELDS = "number,title,labels,state,body,updatedAt,url"
TRUST_QUERY = ("query($owner:String!,$name:String!,$n:Int!){repository(owner:$owner,name:$name){owner{login} "
               "issue(number:$n){author{login} authorAssociation "
               "timelineItems(itemTypes:[LABELED_EVENT,RENAMED_TITLE_EVENT],last:100){nodes{"
               "... on LabeledEvent{createdAt actor{login} label{name}} ... on RenamedTitleEvent{createdAt actor{login}}}} "
               "userContentEdits(first:100){nodes{editedAt editor{login}}}}}}")  # timeline oldest first, edits newest first


class Tracker(ABC):
    """Where tickets come from and where their status goes (labels, comments). PR operations are on a forge:
    `tracker.forge` (GitHub is its own; Loop falls back to the tracker itself for test fakes without one)."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.t = cfg["tracker"]
        self.root = cfg["_root"]

    def key(self, issue):
        m = re.match(self.t["key_pattern"], issue["title"])
        return m.group(1) if m else f"#{issue['number']}"

    def wip(self):
        lab = self.t["labels"]["wip"]
        return [i for i in self.issues().values() if lab in i["labels"]]

    def untrusted(self, issue):
        """Why this ready ticket may not be taken; None when it may."""
        return None

    def pr_ref(self, issue):
        """The PR body's first line: what the PR is for (GitHub closes the issue on merge)."""
        return f"Closes #{issue['number']}"

    shipped_file = None  # a repo file the ticket branch updates for the ticket (ship_text), or None

    @abstractmethod
    def issues(self, refresh=False):
        """{number: issue}; issue = {number, title, labels, state OPEN|CLOSED, body, updatedAt, url}."""

    @abstractmethod
    def get(self, n): ...

    @abstractmethod
    def blockers(self, issue):
        """Numbers of the issues this one is blocked by."""

    @abstractmethod
    def is_done(self, issue): ...

    @abstractmethod
    def candidates(self):
        """Ready, open issues in pick order, each with key, blocked_by, unmet and untrusted."""

    @abstractmethod
    def set_status(self, n, old, new):
        """Move from status old (None: keep others) to new; statuses are the tracker.labels keys."""

    @abstractmethod
    def remove_label(self, n, status): ...

    @abstractmethod
    def close(self, n, reason="completed"): ...

    @abstractmethod
    def create_issue(self, title, body, labels=()): ...

    @abstractmethod
    def issue_comments(self, n):
        """[{author, association, body, created_at}] in posting order."""

    @abstractmethod
    def issue_comment(self, n, body): ...

    @abstractmethod
    def edit_body(self, n, body): ...

    # --- claims across machines (claims.py) --------------------------------
    @abstractmethod
    def claims(self, n):
        """[{host, ts, released, order}] of the ticket, oldest first."""

    @abstractmethod
    def claim(self, n, host, ts, over=None):
        """Record this host's claim on the ticket; over: an orphaned claim (of claims()) this one replaces."""

    @abstractmethod
    def release(self, n, host):
        """Release this host's open claims on the ticket (host None: every host's, the ticket has ended)."""


class GitHubForge:
    """Pull requests, checks and merges on GitHub through gh."""

    def __init__(self, cfg, run=sh):
        self.cfg = cfg
        self.run = run  # tests pass a fake gh runner
        self.root = cfg["_root"]
        self._pr_files = None  # open PRs and their files, until refresh() (the issue list is refreshed)

    def _gh(self, *args, check=True, input=None):
        return self.run(["gh", *args], cwd=self.root, check=check, input=input)

    def refresh(self):
        self._pr_files = None

    def find_pr(self, branch):
        raw = self._gh("pr", "list", "--head", branch, "--state", "all",
                       "--json", "number,state,url,isDraft").stdout
        prs = json.loads(raw)
        return prs[0] if prs else None

    def open_pr_files(self):
        """Open PRs as [{number, branch, files, closes: issue numbers}] (stale-ticket overlap); gh lists at most
        100 files of each PR.
        Cached until issues(refresh=True)."""
        if self._pr_files is None:
            raw = self._gh("pr", "list", "--state", "open", "--limit", "200",
                           "--json", "number,headRefName,files,closingIssuesReferences").stdout
            self._pr_files = [{"number": p["number"], "branch": p["headRefName"],
                               "files": [f["path"] for f in p.get("files") or []],
                               "closes": [i["number"] for i in p.get("closingIssuesReferences") or []]}
                              for p in json.loads(raw or "[]")]
        return self._pr_files

    def pr_state(self, ref):
        raw = self._gh("pr", "view", str(ref), "--json", "number,state,url,isDraft").stdout
        return json.loads(raw)

    def create_pr(self, base, head, title, body_file, draft=False):
        args = ["pr", "create", "--base", base, "--head", head, "--title", title, "--body-file", str(body_file)]
        if draft:
            args.append("--draft")
        url = self._gh(*args).stdout.strip().splitlines()[-1]
        return url

    def pr_body(self, ref):
        """The PR's current body (as edited on GitHub)."""
        return json.loads(self._gh("pr", "view", str(pr_number(ref)), "--json", "body").stdout).get("body") or ""

    def pr_diff(self, ref):
        """The PR's diff (as merged, for the convergence check)."""
        return self._gh("pr", "diff", str(pr_number(ref))).stdout

    def edit_pr_body(self, ref, body_file):
        self._gh("pr", "edit", str(ref), "--body-file", str(body_file))

    def pr_merge_info(self, pr):
        """{isDraft, mergeable: MERGEABLE|CONFLICTING|UNKNOWN, reviewDecision} for merge.policy "auto"."""
        raw = self._gh("pr", "view", str(pr_number(pr)), "--json", "isDraft,mergeable,reviewDecision").stdout
        return json.loads(raw)

    def merge_pr(self, pr, method, sha):
        """Merge now with --merge|--squash|--rebase, only if the head is still sha (a push in between fails it)."""
        self._gh("pr", "merge", str(pr_number(pr)), f"--{method}", "--match-head-commit", sha)

    def base_protection(self, base):
        """What guards merges into base, for merge.policy "auto" and doctor: {readable, required_checks (names),
        required_reviews, warning, note}. Rulesets and classic protection both count. readable False (with a
        warning) when gh may not read them and nothing found requires checks. A plan without protection
        (private repo on a free plan) is readable and unprotected, with a note."""
        rules, w1, n1 = self._protection_read(f"rules/branches/{quote(base)}", "rulesets", base, paged=True)
        classic, w2, n2 = self._protection_read(f"branches/{quote(base)}/protection", "protection", base)
        checks, reviews = [], 0
        for rule in rules if isinstance(rules, list) else []:
            par = rule.get("parameters") or {}
            if rule.get("type") == "required_status_checks":
                checks += [c.get("context") for c in par.get("required_status_checks") or []]
            elif rule.get("type") == "pull_request":
                reviews = max(reviews, par.get("required_approving_review_count") or 0)
        classic = classic if isinstance(classic, dict) else {}
        checks += (classic.get("required_status_checks") or {}).get("contexts") or []
        reviews = max(reviews, (classic.get("required_pull_request_reviews") or {})
                      .get("required_approving_review_count") or 0)
        checks = sorted({c for c in checks if c})
        warning = "" if checks else "; ".join(w for w in (w1, w2) if w)
        return {"readable": not warning, "required_checks": checks, "required_reviews": reviews,
                "warning": warning, "note": n1 or n2}

    def _protection_read(self, endpoint, what, base, paged=False):
        """(parsed answer or None, warning, note) of one protection endpoint. 404: nothing set (no rulesets
        match, or the branch is not protected). "Upgrade to GitHub ...": the plan has no protection."""
        pages = ("--paginate", "--slurp") if paged else ()
        r = self._gh("api", *pages, f"repos/{{owner}}/{{repo}}/{endpoint}", check=False)
        if not r.returncode:
            try:
                ans = json.loads(r.stdout or "null")
            except ValueError:
                return None, f"cannot read the {what} of {base}: gh gave no JSON", ""
            if paged and isinstance(ans, list):  # --slurp: one list per page
                ans = [x for page in ans for x in (page if isinstance(page, list) else [])]
            return ans, "", ""
        msg = _gh_message(r)
        if "Upgrade to GitHub" in msg:
            return None, "", "the repository's plan has no branch protection"
        if str(_json(r.stdout).get("status")) == "404" or "(HTTP 404)" in (r.stderr or ""):  # --paginate: stderr only
            return None, "", ""
        return None, f"cannot read the {what} of {base} (gh exit {r.returncode}: {msg})", ""

    # --- PR follow-up: review comments and CI --------------------------------
    def _pages(self, endpoint):
        pages = json.loads(self._gh("api", "--paginate", "--slurp", endpoint).stdout or "[]")
        return [x for page in pages for x in page]

    def pr_review_comments(self, pr):
        """Inline review comments, review bodies and PR conversation comments, one shape:
        {id, kind: inline|review|issue, author, path, line, body, created_at, resolved, diff_hunk, in_reply_to}."""
        n = pr_number(pr)
        q = ("query($owner:String!,$name:String!,$n:Int!,$endCursor:String){repository(owner:$owner,name:$name)"
             "{pullRequest(number:$n){reviewThreads(first:100,after:$endCursor){nodes{isResolved "
             "comments(first:100){nodes{databaseId}}} pageInfo{hasNextPage endCursor}}}}}")
        pages = json.loads(self._gh("api", "graphql", "--paginate", "--slurp", "-F", "owner={owner}", "-F", "name={repo}",
                                    "-F", f"n={n}", "-f", f"query={q}").stdout)
        threads = [t for p in pages for t in p["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]]
        resolved = {c["databaseId"] for t in threads if t["isResolved"] for c in t["comments"]["nodes"]}

        def one(x, kind, created, path=None, line=None, hunk=None, reply_to=None):
            return {"id": x["id"], "kind": kind, "author": (x.get("user") or {}).get("login"), "path": path,
                    "line": line, "body": x.get("body") or "", "created_at": created, "resolved": x["id"] in resolved,
                    "diff_hunk": hunk, "in_reply_to": reply_to, "association": x.get("author_association")}

        res = [one(x, "inline", x["created_at"], x["path"], x.get("line") or x.get("original_line"),
                   x.get("diff_hunk"), x.get("in_reply_to_id"))
               for x in self._pages(f"repos/{{owner}}/{{repo}}/pulls/{n}/comments")]
        res += [one(x, "review", x.get("submitted_at")) for x in self._pages(f"repos/{{owner}}/{{repo}}/pulls/{n}/reviews")]
        res += [one(x, "issue", x["created_at"]) for x in self._pages(f"repos/{{owner}}/{{repo}}/issues/{n}/comments")]
        return res

    def pr_checks(self, pr):
        """{"sha": head commit, "checks": [{name, bucket, state, link}], "failed_runs": [Actions run ids]}.
        bucket is pass|fail|pending|skipping|cancel; gh exits 8 (pending) or 1 (failed / no checks)."""
        n = str(pr_number(pr))
        sha = json.loads(self._gh("pr", "view", n, "--json", "headRefOid").stdout)["headRefOid"]
        raw = self._gh("pr", "checks", n, "--json", "name,bucket,state,link", check=False).stdout.strip()
        checks = json.loads(raw) if raw.startswith("[") else []
        runs = [int(m.group(1)) for c in checks if c.get("bucket") == "fail"
                for m in [re.search(r"/actions/runs/(\d+)", c.get("link") or "")] if m]
        return {"sha": sha, "checks": checks, "failed_runs": list(dict.fromkeys(runs))}

    def failed_log(self, run_id):
        return self._gh("run", "view", str(run_id), "--log-failed", check=False).stdout

    def reply(self, pr, comment_id, body):
        """Reply in an inline comment's thread."""
        self._gh("api", "-X", "POST", f"repos/{{owner}}/{{repo}}/pulls/{pr_number(pr)}/comments/{comment_id}/replies",
                 "-f", f"body={body}")

    def comment(self, pr, body):
        """Post a PR conversation comment; its URL (gh prints it), or None."""
        return _printed_url(self._gh("pr", "comment", str(pr_number(pr)), "--body", body).stdout)


class GitHub(GitHubForge, Tracker):
    """GitHub issues as tickets; also its own forge (PR operations)."""

    def __init__(self, cfg, run=sh):
        GitHubForge.__init__(self, cfg, run)
        self.t = cfg["tracker"]
        self._cache = None
        self._trust = {}  # (number, updatedAt) -> reason or None: one check per issue version per run
        self._assoc = {}  # login -> association from the collaborator permission

    @property
    def forge(self):
        return self

    # --- issues -----------------------------------------------------------
    def issues(self, refresh=False):
        if self._cache is None or refresh:
            self.refresh()
            raw = self._gh("issue", "list", "--state", "all", "--limit", "1000",
                           "--json", ISSUE_FIELDS).stdout
            self._cache = {}
            for i in json.loads(raw):
                i["labels"] = [l["name"] for l in i["labels"]]
                self._cache[i["number"]] = i
        return self._cache

    def get(self, n):
        i = self.issues().get(n)
        if i is None:
            raw = self._gh("issue", "view", str(n), "--json", ISSUE_FIELDS).stdout
            i = json.loads(raw)
            i["labels"] = [l["name"] for l in i["labels"]]
            self._cache[n] = i
        return i

    def blockers(self, issue):
        body = issue.get("body") or ""
        head = re.compile(r"(?im)^#{1,6}\s*" + re.escape(self.t["blocked_by_heading"]) + r"\b.*$")
        m = head.search(body)
        if not m:
            return []
        rest = body[m.end():]
        nxt = re.search(r"(?m)^#{1,6}\s", rest)
        section = rest[: nxt.start()] if nxt else rest
        nums = re.findall(r"(?:#|/issues/)(\d+)\b", section)
        return sorted({int(x) for x in nums if int(x) != issue["number"]})

    def is_done(self, issue):
        if self.t["labels"]["done"] in issue["labels"]:
            return True
        return self.t["closed_counts_as_done"] and issue["state"] == "CLOSED"

    def candidates(self):
        """Ready, open issues in number order, each annotated with unmet blockers and `untrusted` (why the
        ticket may not be taken, see trust.py; None when it may)."""
        ready = self.t["labels"]["ready"]
        res = []
        for n in sorted(self.issues()):
            i = self.issues()[n]
            if i["state"] != "OPEN" or ready not in i["labels"]:
                continue
            bl = self.blockers(i)
            unmet = [b for b in bl if not self.is_done(self.get(b))]
            res.append({**i, "key": self.key(i), "blocked_by": bl, "unmet": unmet, "untrusted": self.untrusted(i)})
        return res

    # --- trust: who wrote and who labelled the ticket ------------------------
    def untrusted(self, issue):
        """Why this ready issue may not be taken (trust.verdict), None when it may or tracker.trusted_authors_only
        is false. Checked once per issue version (updatedAt; not cached without one); a failed check fails closed."""
        if not self.t["trusted_authors_only"]:
            return None
        k = (issue["number"], issue.get("updatedAt"))
        if k in self._trust:
            return self._trust[k]
        try:
            why = trust.verdict(self.trust_facts(issue["number"]), self.cfg["pr"]["trusted_associations"],
                                self.t["labels"]["ready"])
        except (RuntimeError, ValueError, KeyError, TypeError) as e:  # gh failure or an unexpected answer
            log(f"trust: #{issue['number']} check failed: {type(e).__name__}: {str(e)[:300]}")
            why = trust.FAILED
        if k[1]:
            self._trust[k] = why
        return why

    def trust_facts(self, n):
        """trust.py facts for issue n: one GraphQL call, plus one permission call per other label actor, editor
        or renamer (per run)."""
        raw = self._gh("api", "graphql", "-F", "owner={owner}", "-F", "name={repo}", "-F", f"n={n}",
                       "-f", f"query={TRUST_QUERY}").stdout
        repo = json.loads(raw)["data"]["repository"]
        i, owner = repo["issue"], repo["owner"]["login"]
        author, assoc = (i.get("author") or {}).get("login"), i.get("authorAssociation")

        def of(login):
            return assoc if login and login == author else self.association(login, owner)

        events = i["timelineItems"]["nodes"]
        labelled = [{"label": e["label"]["name"], "actor": (e.get("actor") or {}).get("login"), "at": e["createdAt"]}
                    for e in events if e.get("label")]
        renames = [{"actor": (e.get("actor") or {}).get("login"), "at": e["createdAt"]} for e in events if not e.get("label")]
        edits = [{"editor": (e.get("editor") or {}).get("login"), "at": e["editedAt"]} for e in i["userContentEdits"]["nodes"]]
        return {"author": author, "association": assoc,
                "labelled": [{**e, "association": of(e["actor"])} for e in labelled],
                "edits": [{**e, "association": of(e["editor"])} for e in edits],
                "renames": [{**e, "association": of(e["actor"])} for e in renames]}

    def association(self, login, owner):
        """A user's association from the repo collaborator permission (trust.actor_association); NONE for a
        deleted account or a user the API does not know (HTTP 404). Any other failure raises (RuntimeError,
        ValueError): a network or auth error must not make a maintainer look untrusted."""
        if not login:
            return "NONE"
        if login not in self._assoc:
            r = self._gh("api", f"repos/{{owner}}/{{repo}}/collaborators/{quote(login)}/permission", check=False)
            ans = json.loads(r.stdout or "null") or {}
            if r.returncode and str(ans.get("status")) != "404":
                raise RuntimeError(f"permission of {login}: gh exit {r.returncode}: {(r.stderr or r.stdout)[:300]}")
            self._assoc[login] = trust.actor_association(login, owner, ans.get("permission"))
        return self._assoc[login]

    def set_status(self, n, old, new):
        labels = self.t["labels"]
        args = ["issue", "edit", str(n), "--add-label", labels[new]]
        if old and labels[old] in self.get(n)["labels"]:
            args += ["--remove-label", labels[old]]
        self._gh(*args)
        i = self.get(n)
        i["labels"] = [l for l in i["labels"] if not old or l != labels[old]] + [labels[new]]

    def remove_label(self, n, status):
        lab = self.t["labels"][status]
        if lab in self.get(n)["labels"]:
            self._gh("issue", "edit", str(n), "--remove-label", lab)
            self.get(n)["labels"].remove(lab)

    def close(self, n, reason="completed"):
        if self.get(n)["state"] == "OPEN":
            self._gh("issue", "close", str(n), "--reason", reason, check=False)
            self.get(n)["state"] = "CLOSED"

    # --- issue writes (refine) ----------------------------------------------
    def create_issue(self, title, body, labels=()):
        """Create an issue (body on stdin); returns its number from the URL gh prints last."""
        args = ["issue", "create", "--title", title, "--body-file", "-"]
        for l in labels:
            args += ["--label", l]
        url = self._gh(*args, input=body).stdout.strip().splitlines()[-1]
        n = int(url.rstrip("/").rsplit("/", 1)[-1])
        if self._cache is not None:  # else the next issues() call loads it
            self._cache[n] = {"number": n, "title": title, "body": body, "labels": list(labels), "state": "OPEN"}
        return n

    def issue_comments(self, n):
        """[{author, association, body, created_at}] in posting order."""
        raw = json.loads(self._gh("issue", "view", str(n), "--json", "comments").stdout)
        return [{"author": (c.get("author") or {}).get("login"), "association": c.get("authorAssociation"),
                 "body": c.get("body") or "", "created_at": c.get("createdAt")} for c in raw.get("comments") or []]

    def issue_comment(self, n, body):
        """Post a comment; its URL (gh prints it), or None."""
        return _printed_url(self._gh("issue", "comment", str(n), "--body-file", "-", input=body).stdout)

    def edit_body(self, n, body):
        self._gh("issue", "edit", str(n), "--body-file", "-", input=body)
        self.get(n)["body"] = body

    def claims(self, n):
        """Claim comments in posting order; order and id are the comment's number (its URL anchor)."""
        raw = json.loads(self._gh("issue", "view", str(n), "--json", "comments").stdout)
        res = []
        for c in raw.get("comments") or []:
            got, m = claims_.parse(c.get("body")), re.search(r"issuecomment-(\d+)", c.get("url") or "")
            if got and m:
                res.append({**got, "order": int(m.group(1)), "id": int(m.group(1))})
        return res

    def claim(self, n, host, ts, over=None):
        """A claim comment, and the issue assigned to the gh user (best effort: one user may run several hosts)."""
        if over:  # the orphaned claim is closed, so status stops listing it
            self._released(over)
        self._gh("issue", "comment", str(n), "--body-file", "-", input=claims_.text(host, ts))
        self._gh("issue", "edit", str(n), "--add-assignee", "@me", check=False)

    def _released(self, c):
        self._gh("api", "-X", "PATCH", f"repos/{{owner}}/{{repo}}/issues/comments/{c['id']}", "-F", "body=@-",
                 input=claims_.text(c["host"], c["ts"], released=True))

    def release(self, n, host):
        """This host's (None: every) open claim comments edited to released; the gh user unassigned (best effort)
        unless another host's claim is still open (one gh user may run several machines)."""
        others = False
        for c in self.claims(n):
            if c["released"]:
                continue
            if host is None or c["host"] == host:
                self._released(c)
            else:
                others = True
        if not others:
            self._gh("issue", "edit", str(n), "--remove-assignee", "@me", check=False)


def _printed_url(stdout):
    last = (stdout or "").strip().splitlines()[-1:] or [""]
    return last[0] if last[0].startswith("http") else None


def pr_number(ref):
    """42 from 42, "42" or a PR URL ending in /pull/42."""
    return int(str(ref).rstrip("/").rsplit("/", 1)[-1])


class Markdown(Tracker):
    """Tickets from a Markdown backlog (backlog.py) read from <remote>/<base>:<tracker.file>, so only committed,
    pushed items count (whoever can push is trusted). In-flight changes (status, edited body, notes, split items)
    are local, in runs/backlog-status.json, over the file until the base shows the item done; the ticket branch
    commits the item's final status (ship_item), so merging the PR marks it done. PRs go to GitHub (forge)."""

    def __init__(self, cfg, run=sh, forge=None):
        super().__init__(cfg)
        self.run = run
        self.forge = forge or GitHubForge(cfg, run)
        self._cache = None

    @property
    def shipped_file(self):
        return self.t["file"]

    def pr_ref(self, issue):
        return f"Backlog item {issue['id']} ({self.t['file']})"  # never "Closes #n": that would close a GitHub issue

    def ship_text(self, text, n, failure):
        """text (the branch's backlog) with item n's final status (done, needs_human on failure) and its local
        body and notes; a local split item is appended first. Shipping twice changes nothing more."""
        i = self.get(n)
        ov = self._overlay()
        if i["id"] not in {x["id"] for x in backlog.parse(text)}:
            text = text.rstrip("\n") + "\n\n" + ov["added"].get(i["id"], f"## {i['title']}\n").rstrip("\n") + "\n"
        o = ov["items"].get(i["id"]) or {}
        if o.get("body"):
            text = backlog.set_body(text, i["id"], o["body"])
        have = next(x for x in backlog.parse(text) if x["id"] == i["id"])["notes"]
        for note in o.get("notes") or []:
            if note not in have:
                text = backlog.add_note(text, i["id"], note["author"], note["at"], note["body"])
        return backlog.set_status(text, i["id"], "needs_human" if failure else "done")

    @property
    def overlay_path(self):
        return config.runs_dir(self.cfg) / "backlog-status.json"

    def base_text(self):
        """The backlog file on <remote>/<base>; RuntimeError when it is not there."""
        b, f = self.cfg["branch"], self.t["file"]
        r = self.run(["git", "show", f"{b['remote']}/{b['base']}:{f}"], cwd=self.root, check=False)
        if r.returncode:
            raise RuntimeError(f"{f} not found on {b['remote']}/{b['base']}: commit and push it "
                               f"(git show: {(r.stderr or '').strip()[:200]})")
        return r.stdout

    def _overlay(self, change=None):
        """The local overlay {items: {id: {status, body, notes}}, added: {id: item text}}; change(ov) edits it
        under a lock (parallel children share it)."""
        with flock(config.runs_dir(self.cfg) / "backlog-status.lock"):
            ov = read_json(self.overlay_path, None) or {}
            ov.setdefault("items", {})
            ov.setdefault("added", {})
            if change:
                change(ov)
                write_json(self.overlay_path, ov)
        if change:
            self._cache = None
        return ov

    def _items(self):
        text = self.base_text()
        bad = backlog.problems(text)
        if bad:
            raise RuntimeError(f"{self.t['file']}: " + "; ".join(bad) + " (agent-kit doctor lists them)")
        items = backlog.parse(text)
        base = {i["id"]: i for i in items}
        done = {k for k, i in base.items() if i["status"] == "done"}
        committed = {k for k, t in self._overlay()["added"].items()  # a split item someone committed as it was
                     if k in base and backlog.parse(t)[0]["title"] == base[k]["title"]}
        ov = self._overlay()
        if done & set(ov["items"]) or committed:  # the base caught up: drop what is merged
            def prune(o):
                o["items"] = {k: v for k, v in o["items"].items() if k not in done}
                o["added"] = {k: v for k, v in o["added"].items() if k not in committed}
            ov = self._overlay(prune)
        numbers = {i["number"] for i in items}
        self._clashes = []
        for k, t in ov["added"].items():
            item = backlog.parse(t)[0]
            if k in base or item["number"] in numbers:  # kept locally, never silently lost (doctor names it)
                self._clashes.append(k)
            else:
                items.append(item)
        self._base = base
        return items, ov

    def local_changes(self):
        """What lives only in the local overlay (doctor): items changed, split items not committed, split items
        whose ID or number a pushed item took, items done here (merged PR) but not in the file, notes not in it."""
        self.issues()
        ov = self._overlay()
        local = ov["items"]
        return {"changed": sorted(local), "added": sorted(k for k in ov["added"] if k not in self._clashes),
                "clashes": sorted(self._clashes),
                "done_not_in_file": sorted(k for k, o in local.items() if o.get("status") == "done"
                                           and (self._base.get(k) or {}).get("status") != "done"),
                "notes_not_in_file": sum(len(o.get("notes") or []) for o in local.values())}

    def issues(self, refresh=False):
        if self._cache is None or refresh:
            self.forge.refresh()
            items, ov = self._items()
            numbers = {i["id"]: i["number"] for i in items}
            labels, crit = self.t["labels"], self.cfg["refine"]["criteria_heading"]
            self._cache = {}
            for i in items:
                o = ov["items"].get(i["id"]) or {}
                st = o.get("status") or i["status"]
                self._cache[i["number"]] = {
                    "number": i["number"], "title": f"{i['id']}: {i['title']}", "id": i["id"], "status": st,
                    "labels": [labels[st]] if st in labels else [], "state": "CLOSED" if st == "done" else "OPEN",
                    "body": (f"Where: {i['where']}\n\n" if i["where"] else "")  # stale-ticket triage reads paths
                    + backlog.loop_body(o.get("body") or i["body"], crit), "updatedAt": None,
                    "url": f"{self.t['file']}#{i['id']}", "priority": i["priority"], "where": i["where"],
                    "blockers": sorted({numbers[b] for b in i["blocked_by"] if b in numbers}),
                    "notes": i["notes"] + (o.get("notes") or [])}
        return self._cache

    def get(self, n):
        try:
            return self.issues()[n]
        except KeyError:
            raise RuntimeError(f"{self.t['file']}: no item number {n}") from None

    def blockers(self, issue):
        return [b for b in issue["blockers"] if b != issue["number"]]

    def is_done(self, issue):
        return issue["status"] == "done"

    def candidates(self):
        """Ready items by priority (none last), then number."""
        res = []
        for i in self.issues().values():
            if i["status"] != "ready":
                continue
            bl = self.blockers(i)
            res.append({**i, "key": self.key(i), "blocked_by": bl,
                        "unmet": [b for b in bl if not self.is_done(self.get(b))], "untrusted": None})
        return sorted(res, key=lambda i: (i["priority"] is None, i["priority"] or 0, i["number"]))

    def _set(self, n, **kv):
        id_ = self.get(n)["id"]
        self._overlay(lambda o: o["items"].setdefault(id_, {}).update(kv))

    def set_status(self, n, old, new):
        self._set(n, status=new)

    def remove_label(self, n, status):
        if self.get(n)["status"] == status:
            self._set(n, status="todo")

    def close(self, n, reason="completed"):
        if self.get(n)["status"] != "done":
            self._set(n, status="done")

    # --- claims: a ref on the remote per item, so every clone sees it; a push creates it or fails ----------
    def _claim_ref(self, n):
        return f"refs/agent-kit/claims/{self.get(n)['id']}"

    def _git(self, *args, check=True, **kw):
        return self.run(["git", *args], cwd=self.root, check=check, **kw)

    def claims(self, n):
        """The item's claim ([] or one), read from the remote; id is the claim commit."""
        remote, ref = self.cfg["branch"]["remote"], self._claim_ref(n)
        line = self._git("ls-remote", remote, ref).stdout.split()
        if not line:
            return []
        self._git("fetch", "-q", remote, ref)  # fails closed: an unreadable claim must not read as none
        got = claims_.parse(self._git("cat-file", "commit", line[0]).stdout)
        return [{**got, "order": 0, "id": line[0]}] if got else []

    def claim(self, n, host, ts, over=None):
        """Push a claim commit (empty tree) to the item's ref; an existing ref other than `over` is left alone."""
        env = {**os.environ, "GIT_AUTHOR_NAME": "agent-kit", "GIT_AUTHOR_EMAIL": "agent-kit@localhost",
               "GIT_COMMITTER_NAME": "agent-kit", "GIT_COMMITTER_EMAIL": "agent-kit@localhost"}
        tree = self._git("mktree", input="").stdout.strip()
        sha = self._git("commit-tree", tree, "-m", claims_.text(host, ts), env=env).stdout.strip()
        ref = self._claim_ref(n)
        lease = [f"--force-with-lease={ref}:{over['id']}"] if over else []
        r = self._git("push", "-q", *lease, self.cfg["branch"]["remote"], f"{sha}:{ref}", check=False)
        if r.returncode and not self._git("ls-remote", self.cfg["branch"]["remote"], ref).stdout.strip():
            raise RuntimeError(f"claim push failed: {(r.stderr or '').strip()[-300:]}")  # not a lost race: no ref

    def release(self, n, host):
        """Delete the item's claim ref when it is this host's (host None: whoever's)."""
        ref = self._claim_ref(n)
        for c in self.claims(n):
            if host is None or c["host"] == host:
                self._git("push", "-q", f"--force-with-lease={ref}:{c['id']}", self.cfg["branch"]["remote"], f":{ref}",
                          check=False)

    def create_issue(self, title, body, labels=()):
        """A new item (a refine split part, an audit finding), local until committed to the file; its number is the
        next free one. Field lines at the top of body (Where:, Priority:) go into the item's fields."""
        items = self.issues()
        taken = [*items, *(backlog.parse(t)[0]["number"] for t in self._overlay()["added"].values())]
        n = max(taken, default=0) + 1
        first = next(iter(items.values()), None)
        id_ = f"{first['id'].rsplit('-', 1)[0] if first else 'BL'}-{n}"
        by_label = {v: k for k, v in self.t["labels"].items()}
        st = next((by_label[l] for l in labels if l in by_label), "todo")
        lines = (body or "").splitlines()
        k = next((j for j, line in enumerate(lines) if not backlog.FIELD.match(line)), len(lines))
        fields = [line for line in lines[:k] if not line.lower().startswith("status")]  # Where:, Priority: of an audit item
        rest = backlog.stored_body("\n".join(lines[k:]).lstrip("\n"), self.cfg["refine"]["criteria_heading"])
        text = "\n".join([f"## {id_}: {title}", f"Status: {st}", *fields]) + f"\n\n{rest}"
        self._overlay(lambda o: o["added"].__setitem__(id_, text))
        return n

    def issue_comments(self, n):
        """The item's notes; all count as the owner's (the file is written by whoever may push, the rest by
        agent-kit)."""
        return [{"author": x["author"], "association": "OWNER", "body": x["body"], "created_at": x["at"]}
                for x in self.get(n)["notes"]]

    def issue_comment(self, n, body):
        i = self.get(n)
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        note = {"author": "agent-kit", "at": at, "body": body}
        self._overlay(lambda o: o["items"].setdefault(i["id"], {}).setdefault("notes", []).append(note))
        return i["url"]

    def edit_body(self, n, body):
        where = self.get(n)["where"]
        if where and body.startswith(f"Where: {where}\n\n"):  # issues() adds it from the field
            body = body[len(f"Where: {where}\n\n"):]
        self._set(n, body=backlog.stored_body(body, self.cfg["refine"]["criteria_heading"]))


def make(cfg):
    kind = cfg["tracker"]["type"]
    if kind == "github":
        return GitHub(cfg)
    if kind == "markdown":
        return Markdown(cfg)
    raise SystemExit(f"tracker type '{kind}' is not supported yet (add an adapter in agentkit/tracker.py)")


def default_branch(cwd):
    try:
        ref = out(["git", "symbolic-ref", "refs/remotes/origin/HEAD"], cwd=cwd)
        return ref.rsplit("/", 1)[-1]
    except RuntimeError:
        return "main"


def _json(text):
    try:
        ans = json.loads(text or "null")
    except ValueError:
        return {}
    return ans if isinstance(ans, dict) else {}


def _gh_message(r):
    return (_json(r.stdout).get("message") or (r.stderr or r.stdout or "").strip())[:200]
