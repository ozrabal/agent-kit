"""Per-project config: kit defaults deep-merged with <repo>/.agent/config.json."""
import copy
import os
from pathlib import Path

from .util import main_root, read_json

DEFAULTS = {
    "tracker": {
        "type": "github",  # github | markdown (tickets from `file` on the base branch, PRs still on GitHub)
        "file": "BACKLOG.md",
        "labels": {"ready": "ready-for-agent", "wip": "in-progress", "done": "done", "needs_human": "needs-human",
                   "refine": "needs-refinement"},
        "blocked_by_heading": "blocked by",
        "key_pattern": r"^([A-Za-z][A-Za-z0-9]*-\d+[a-z]?)\b",
        "closed_counts_as_done": True,
        # a ready issue is a ticket only when its author or its ready-labeller is trusted (pr.trusted_associations)
        # and its body was not edited by an untrusted user after labelling; false: any ready issue (pre-#43)
        "trusted_authors_only": True,
    },
    # where claude sessions run: local (a subprocess here) | container (docker/podman, agentkit/container.py;
    # gates, autofix, setup and checks run there too)
    "runner": {"type": "local",
               "container": {"runtime": "docker",  # docker | podman
                             "image": "",  # empty: the devcontainer's image, else its build.dockerfile built once
                             "devcontainer": ".devcontainer/devcontainer.json",
                             "network": "default"}},  # none: gates, autofix, setup and checks get no network
    "branch": {"base": "main", "remote": "origin", "name": "{key}-{slug}"},
    "workspace": {
        "mode": "worktree",  # worktree | branch
        "dir": "{repo}/../.agent-wt/{repo_name}",
        "setup": [],
        "env": {},  # values may use ${VAR} from the driver's environment, so secrets need not be committed
        "pass_env": [],  # names (globs) kept although secrets.strip matches them (Claude Code's own auth always is)
    },
    # environment names (globs) removed before a claude session, gate, autofix or setup command runs
    "secrets": {"strip": ["GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "*_TOKEN", "*_SECRET*", "*_KEY",
                          "*PASSWORD*", "AWS_*", "AZURE_*", "GOOGLE_APPLICATION_CREDENTIALS"]},
    "autofix": [],
    "gates": [],
    "file_gates": [],  # {"name", "match": glob, "cmd": "... {file}", "timeout"}: run by the post-edit hook
    "hooks": {"stop_gate": True, "stop_max_blocks": 2, "file_gate_timeout": 60, "note_chars": 600,
              "error_window_hours": 24,
              "repeat_limit": 3},  # the n-th identical failed tool call in a session (10 min) gets "stop and diagnose"; 0 = off
    # PreToolUse scope guard; active during a loop run, or always when "always" is true. protected and deny_bash
    # are the defaults: a project adds to them with extra_protected / extra_deny_bash and cannot remove them
    "guard": {
        "always": False,
        "required": True,  # run / address refuse while the guard hook is not committed (or in the user's settings)
        "extra_protected": [], "extra_deny_bash": [],
        "protected": [".git/**", ".agent/**", ".claude/**", ".github/**", ".husky/**", ".githooks/**", "**/.env*"],
        "deny_bash": [
            r"\bgit\s+push\b", r"\bgit\s+reset\s+--hard\b", r"\bgh\s+pr\s+merge\b",
            r"\brm\s+(-\S+\s+)*(/|~/?|\$HOME/?)(\*|\s|$)",  # rm -rf / or ~
            r"\bcurl\b[^|;&]*\|\s*(sudo\s+)?(ba|z|da)?sh\b",  # curl ... | sh
            r">>?\s*(~|\$HOME)/", r"\btee\b[^;&|]*\s(~|\$HOME)/",  # writes to ~/
            r"\b(cp|mv)\b[^;&|]*\s(~|\$HOME)(/\S*)?\s*($|[;&|])",
            # read-only commands of the allowlist that can write files or run a program
            r"\bgit\b[^;&|]*\s--(output|ext-diff)\b", r"\bgit\s+difftool\b", r"\brg\b[^;&|]*\s--pre\b",
            # skipping or rewriting the project's checks and history
            # (`git push` above covers force pushes too)
            r"--no-verify\b", r"\bgit\s+commit\b.*\s-[a-zA-Z]*n[a-zA-Z]*(\s|$)", r"\bHUSKY=0\b", r"\bcore\.hooksPath\b",
            r"(~|\$HOME|\$\{HOME\}|/(Users|home)/[^/\s]+)/\.(ssh|aws|claude)\b",  # credentials, the user's Claude settings
            r"(>>?|\btee\s+(-\S+\s+)*)\s*\S*\.env\b", r"\b(cp|mv)\b.*\s\S*\.env[\w.-]*\s*$",  # writes to .env*
            r"\bsed\b.*\s-i\S*\s(.*\s)?\S*\.env[\w.-]*(\s|$)",
        ],
    },
    # policy "pause": a human merges; "auto": a follow-up poll (run --wait, address) merges a PR once CI is green,
    # nothing is new or pending and no review asks for changes (gh pr merge --<method>; no LLM call)
    # allow_unprotected: auto-merge even when branch.base has no required checks (or they cannot be read)
    "merge": {"policy": "pause", "method": "squash", "require_checks": True, "allow_unprotected": False,
              "max_open_prs": 1, "poll_seconds": 120},
    "loop": {
        # before implement: "off" | "check" (script check, skip failing tickets) | "auto" (+ one lean LLM proposal)
        "refine": "check",
        # script triage before implement (no LLM): named paths deleted, an open PR touching the same files (the
        # ticket waits), a `Check:` line that already passes or is broken; a stale ticket gets the refine label
        "triage": True,
        "check_timeout": 600,  # seconds a `Check:` may run (triage: then it counts as still to do)
        "checks": True,  # run each ticket `Check:` after gates: it must fail on the base and pass on the branch
        # tickets a run may take: "E18-01..E18-04", "E18-*", "E18-01,#42" (null = all ready); `--keys` overrides it
        "scope": None,
        # when a scoped run ends with every in-scope ticket merged: one lean call checks each acceptance criterion
        # exists, is not a stub and is wired into a caller; gaps become tickets with the refine label (#73)
        "converge": True,
        # tickets at the same time (each its own worktree and process), never more than merge.max_open_prs open PRs
        "parallel": 1,
        # claims across machines (#67): a taken ticket is claimed in the tracker (GitHub: a comment and the gh user
        # assigned; Markdown: a ref refs/agent-kit/claims/<id> on the remote); others skip it for claim_hours, an older
        # claim is orphaned (status shows it, it may be taken). null = off. claim_host: this machine's name (null = hostname)
        "claim_hours": 12, "claim_host": None,
        # implement may stop and ask (issue comment, label needs_human); answered on the issue, the session resumes
        "questions": {"enabled": False, "max_rounds": 2, "default_after_hours": None},
        # plan-first (#68): tickets of these sizes get a read-only plan session first, posted on the issue for
        # approval; [] = off. Size: a `size:L` label, a `Size: L` line, else the estimate below (any threshold
        # reached: acceptance criteria, body chars, paths named; 0 = not used)
        "plan_first": ["L"],
        "size": {"M": {"criteria": 3, "chars": 1500, "paths": 3}, "L": {"criteria": 6, "chars": 4000, "paths": 8}},
        # stages (agent-kit log shows each result): disable optional ones ("triage"), add a project stage after a
        # named one: {"name": "docs", "after": "quality", "run": "make docs"} or "prompt": "<rule the diff must follow>"
        "stages": {"disable": [], "add": []},
        "max_fix_rounds": 2, "max_review_rounds": 2, "timeout_seconds": 3600,
        "max_ci_rounds": 2, "max_comment_rounds": 2,  # per PR, after it is open (agent-kit address / run --wait)
        "max_fix_rounds_ticket": 6,  # gate-fix rounds over all passes of a ticket (max_fix_rounds is per pass)
        # red/green: the branch's new tests must fail on the base; gate null = first gate named *test*
        "tdd": {"enabled": False, "gate": None,
                "test_paths": ["tests/**", "**/*_test.*", "**/test_*.*", "**/*.test.*", "**/*.spec.*"]},
    },
    # escalate: model for the last gate-fix and the last review-fix round (null = models.implement)
    "models": {"implement": "sonnet", "review": "opus", "review_light": "sonnet", "summarize": "haiku",
               "triage": "haiku", "escalate": None, "refine": "sonnet", "retro": "sonnet", "verify": "sonnet", "audit": "sonnet",
               "plan": "sonnet", "converge": "sonnet"},
    "effort": {"implement": None, "review": None, "summarize": "low", "retro": None},
    # per call (--max-budget-usd); ticket_max: a ticket's total (cost.jsonl), run_max: one `agent-kit run`'s total
    # (parallel children included); null = no cap. A call gets at most what is left; nothing left: needs_human
    "budget_usd": {"implement": 8, "fix": 3, "review": 3, "summarize": 0.5, "triage": 0.3, "refine": 0.5, "retro": 0.5, "audit": 0.5, "plan": 1,
                   "verify": 0.3, "converge": 0.5, "ticket_max": 20, "run_max": None},
    # max_turns per step kind (implement, fix-gates, review, ...) or group (fix, answer): passed as --max-turns
    "limits": {"max_turns": {}},
    # agent-kit retro: a group is "repeated" in >= min_runs runs; error_lines per failing gate; top items
    # per report section; max_chars of the report and known_chars of the known rules/gotchas sent to the one LLM call
    "retro": {"min_runs": 2, "error_lines": 3, "top": 10, "max_chars": 12000, "known_chars": 3000},
    # the script check: items under criteria_heading; max_chars 0 = no limit; above max_criteria = too big
    "refine": {"criteria_heading": "acceptance criteria", "max_chars": 8000, "max_criteria": 8},
    "implement": {
        "permission_mode": "acceptEdits",
        "tools": "Bash,Read,Edit,Write,Glob,Grep",
        "allow_bash": [],  # extra Bash patterns; gate/autofix commands are allowed exactly already
        "allow_unsafe_bash": False,  # true: run/address start although allow_bash opens any command
    },
    "review": {
        "tools": "Read,Glob,Grep",
        "diff_chars": 60000,
        "block_on": ["blocker", "major"],
        "exclude": ["*.lock", "*-lock.json", "*.lock.json", ".knowledge/*", "*.snap", "*.min.*"],
        "skip_paths": ["*.md", "docs/**", "*.txt"],  # every changed file matches: no review
        "skip_under_lines": 0,  # skip at or under this many lines (0 = never), unless criteria
        "risky_paths": [],  # any changed file matches: models.review
        # regexes added to riskscan.DEFAULTS (never replacing them): a match in an added line is a forced check of
        # the review and makes it full
        "patterns": [],
        "light_max_lines": 300,  # above this: models.review, else models.review_light
        # specialist reviews {name, paths, prompt, model}: a changed file in paths makes the review full and the
        # matching ones run in place of the general review (prompt: a kit name or a repo .md file; model null =
        # models.review). [] = none
        "perspectives": [
            {"name": "security", "prompt": "security", "model": None,
             "paths": ["**/auth/**", "**/security/**", "**/permissions/**", ".github/workflows/**"]},
            {"name": "database", "prompt": "database", "model": None,
             "paths": ["**/migrations/**", "**/migrate/**", "*.sql", "**/schema.prisma", "**/alembic/**"]},
            {"name": "infra", "prompt": "infra", "model": None,
             "paths": ["*.tf", "*.tfvars", "**/Dockerfile", "**/Dockerfile.*", "**/docker-compose*.yml", "**/k8s/**",
                       "**/helm/**", "**/terraform/**"]},
        ],
        # a fresh lean call (models.verify) checks each blocking finding against its file's diff; REFUTED ones do
        # not fail the round (PR body: Disputed). Up to verify_max per round; the rest still block
        "verify": True,
        "verify_max": 5,
    },
    "pr": {"sections": ["Summary", "Evidence"], "include_review": True, "draft_on_fail": True,
           "post_replies": False,
           # only comments by these GitHub author associations are triaged (anyone else's could steer the agent)
           "trusted_associations": ["OWNER", "MEMBER", "COLLABORATOR"]},  # post triage reply drafts on the PR (else only .agent/runs/<n>/replies.md)
    "kb": {
        "dir": ".knowledge",
        "include_ext": [
            ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte", ".py", ".rs", ".go",
            ".java", ".kt", ".swift", ".rb", ".php", ".cs", ".c", ".h", ".cpp", ".hpp", ".sql",
            ".sh", ".md", ".toml", ".yml", ".yaml", ".css", ".scss",
        ],
        "exclude": [
            "*.lock", "*-lock.*", "*.min.*", "dist/*", "build/*", "vendor/*", "node_modules/*",
            "*/gen/*", "*.generated.*", ".knowledge/*", ".agent/*", "CHANGELOG.md",
        ],
        "max_file_kb": 200,
        "llm_summaries": True,
        "batch_chars": 40000,
        "context_chars": 12000,
        "context_files": 12,
        "inbox": True,  # learned lessons wait in <dir>/inbox/ for `kb promote`; false = straight into gotchas/conventions
        "inbox_days": 14,  # doctor warns about inbox lessons older than this
        "publish_branch": "agent-kit/kb-refresh",  # `kb publish` pushes the generated index here, one PR
        "publish_every": 0,  # run `kb publish` after this many merged tickets (reconcile); 0 = only by hand
    },
}


def _merge(base, over):
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


# Run statuses while the loop's Claude session works (set in loop.py); the guard is active only then.
IMPLEMENTING, FIXING_REVIEW = "implementing", "fixing-review-"
FOLLOWING = ("pr_open", FIXING_REVIEW + "comments", FIXING_REVIEW + "ci")  # polled; a fix status = interrupted fix


def config_path(root):
    return Path(root) / ".agent" / "config.json"


RETRO_LOG, RETRO_COST_LOG = "retro.jsonl", "retro-cost.jsonl"  # in runs_dir: one row per retro; its LLM calls
AUDIT_LOG, AUDIT_COST_LOG = "audit.jsonl", "audit-cost.jsonl"  # in runs_dir: one row per audit; its LLM calls
CONVERGE_LOG = "converge.jsonl"  # in runs_dir: one row per convergence check of a finished scope (Loop._converge)
KB_LOG = "kb.jsonl"  # in runs_dir: one row per index refresh (after a merge) and per `kb publish`
RUNS_LOG = "runs.jsonl"  # in runs_dir: one row per `agent-kit run` (start, end, exit, its Done / Not done / Needs you block)
RETRIES_LOG = "retries.jsonl"  # in runs_dir: one row per gh error retried (or given up on) by `run --wait`
RETRY_SECONDS = (30, 60, 120)  # `run --wait`: the waits before each retry of a failed gh call; then the run exits


def runs_dir(cfg):
    """Local run state: .agent/runs/<issue>/ plus hooks.jsonl, kb-cost.jsonl, retro.jsonl and retro-cost.jsonl."""
    return Path(cfg["_root"]) / ".agent" / "runs"


def hook_state_path(cfg, environ=None):
    """Per Claude session: Stop-hook block counters (key = session id) and repeat-hook failure hashes (`repeat:<session id>`); local, gitignored."""
    if (os.environ if environ is None else environ).get("AGENT_KIT_CONTAINER"):  # .agent is read-only in the container; only runs/ is writable
        return runs_dir(cfg) / "hook-state.json"
    return Path(cfg["_root"]) / ".agent" / "hook-state.json"


def unknown_keys(user, defaults, prefix=""):
    """Dotted paths of keys in user that DEFAULTS does not know. An empty dict in DEFAULTS
    (like workspace.env) is a free-form map, so its keys are not checked."""
    found = []
    for k, v in user.items():
        path = prefix + k
        if k not in defaults:
            found.append(path)
        elif isinstance(v, dict) and isinstance(defaults[k], dict) and defaults[k]:
            found += unknown_keys(v, defaults[k], path + ".")
    return found


GUARD_LISTS = (("protected", "extra_protected"), ("deny_bash", "extra_deny_bash"))


def guard_block(user_guard):
    """The guard settings in effect: each default list plus the project's extra_* entries, and its entries under
    the old key (protected, deny_bash: they used to replace the defaults, now they only add). `_old_keys` lists the
    old keys the project still uses (doctor asks to rename them)."""
    user_guard = user_guard if isinstance(user_guard, dict) else {}
    g = _merge(copy.deepcopy(DEFAULTS["guard"]), user_guard)
    for key, extra in GUARD_LISTS:
        added = [*(user_guard.get(key) or []), *(user_guard.get(extra) or [])]
        g[key] = list(dict.fromkeys([*DEFAULTS["guard"][key], *added]))
    g["_old_keys"] = [key for key, _ in GUARD_LISTS if key in user_guard]
    return g


class ConfigError(RuntimeError):
    """.agent/config.json has the wrong shape; a RuntimeError, so the CLI prints it as one line."""


def _kind(v):
    return {str: "a string", list: "a list", bool: "a boolean", int: "a number", float: "a number"}.get(type(v), "null")


def shape_problems(user, defaults=None, prefix=""):
    """Dotted paths whose value is not an object where DEFAULTS has one (`tracker: "github"`), with what it is."""
    defaults = DEFAULTS if defaults is None else defaults
    found = []
    for k, v in user.items():
        d = defaults.get(k)
        if not isinstance(d, dict):
            continue
        if not isinstance(v, dict):
            found.append(f"{prefix}{k} must be a JSON object (got {_kind(v)})")
        elif d:  # an empty default (workspace.env) is a free-form map
            found += shape_problems(v, d, f"{prefix}{k}.")
    return found


def load(cwd=None):
    root = main_root(cwd)
    path = config_path(root)
    user = read_json(path, {})
    bad = shape_problems(user) if isinstance(user, dict) else [f"the config must be a JSON object (got {_kind(user)})"]
    if bad:
        raise ConfigError(f"{path.relative_to(root)}: {'; '.join(bad)}")
    cfg = _merge(copy.deepcopy(DEFAULTS), user)
    if isinstance(user, dict):
        cfg["guard"] = guard_block(user.get("guard"))
    if cfg["tracker"]["type"] == "markdown" and cfg["tracker"]["file"] not in cfg["guard"]["protected"]:
        cfg["guard"]["protected"].append(cfg["tracker"]["file"])  # only the loop writes the backlog (ship_item)
    cfg["_root"] = str(root)
    cfg["_configured"] = bool(user)
    return cfg


def fmt(s, cfg, **extra):
    """Expand {repo}, {repo_name} and extra placeholders in config strings."""
    root = Path(cfg["_root"])
    vals = {"repo": str(root), "repo_name": root.name, **extra}
    try:
        return s.format(**vals)
    except (KeyError, IndexError):
        return s
