"""Issue tracker adapter. Only GitHub for now; the loop talks to this interface:
issues(), get(n), key(issue), blockers(issue), is_done(issue), candidates(),
set_status(n, old, new), remove_label(n, status), close(n, reason), create_issue(title, body, labels), issue_comments(n),
issue_comment(n, body), edit_body(n, body), find_pr(branch), pr_body(ref), open_pr_files(), create_pr(...), pr_state(ref),
pr_review_comments(pr), pr_checks(pr), failed_log(run_id), reply(pr, comment_id, body), comment(pr, body).
"""
import json
import re
from urllib.parse import quote

from . import trust
from .util import log, out, sh

ISSUE_FIELDS = "number,title,labels,state,body,updatedAt,url"
TRUST_QUERY = ("query($owner:String!,$name:String!,$n:Int!){repository(owner:$owner,name:$name){owner{login} "
               "issue(number:$n){author{login} authorAssociation "
               "timelineItems(itemTypes:[LABELED_EVENT,RENAMED_TITLE_EVENT],last:100){nodes{"
               "... on LabeledEvent{createdAt actor{login} label{name}} ... on RenamedTitleEvent{createdAt actor{login}}}} "
               "userContentEdits(first:100){nodes{editedAt editor{login}}}}}}")  # timeline oldest first, edits newest first


class GitHub:
    def __init__(self, cfg, run=sh):
        self.cfg = cfg
        self.run = run  # tests pass a fake gh runner
        self.t = cfg["tracker"]
        self.root = cfg["_root"]
        self._cache = None
        self._trust = {}  # (number, updatedAt) -> reason or None: one check per issue version per run
        self._assoc = {}  # login -> association from the collaborator permission
        self._pr_files = None  # open PRs and their files, until the issue list is refreshed

    def _gh(self, *args, check=True, input=None):
        return self.run(["gh", *args], cwd=self.root, check=check, input=input)

    # --- issues -----------------------------------------------------------
    def issues(self, refresh=False):
        if self._cache is None or refresh:
            self._pr_files = None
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

    def key(self, issue):
        m = re.match(self.t["key_pattern"], issue["title"])
        return m.group(1) if m else f"#{issue['number']}"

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

    def wip(self):
        lab = self.t["labels"]["wip"]
        return [i for i in self.issues().values() if lab in i["labels"]]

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

    # --- pull requests ----------------------------------------------------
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


def _printed_url(stdout):
    last = (stdout or "").strip().splitlines()[-1:] or [""]
    return last[0] if last[0].startswith("http") else None


def pr_number(ref):
    """42 from 42, "42" or a PR URL ending in /pull/42."""
    return int(str(ref).rstrip("/").rsplit("/", 1)[-1])


def make(cfg):
    kind = cfg["tracker"]["type"]
    if kind == "github":
        return GitHub(cfg)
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
