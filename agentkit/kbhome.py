"""The index home (#51): a detached kit worktree at <remote>/<base> that holds the fresh local index.

Ticket branches never commit the generated index (kb.generated). After reconcile sees a merge the loop moves this
worktree to the new <remote>/<base> and runs an incremental `kb update` there (LLM summaries only for new files).
Context packs and new ticket worktrees read the index from here; `agent-kit kb publish` ships it in one PR.
The user's own checkout is never touched.
"""
import contextlib
import os
import tempfile
from pathlib import Path

from . import kb
from .config import KB_LOG, fmt, runs_dir
from .util import log, out, read_json, read_jsonl, sh

TITLE = "chore(kb): refresh index"  # the publish commit and PR title
HOME = "_kb-index"  # folder name inside workspace.dir, beside the ticket worktrees


def home(cfg):
    return Path(fmt(cfg["workspace"]["dir"], cfg)).resolve() / HOME


def _upstream(cfg):
    return f"{cfg['branch']['remote']}/{cfg['branch']['base']}"


def _fetch(cfg, root, lock):
    with lock():
        sh(["git", "fetch", "-q", cfg["branch"]["remote"], cfg["branch"]["base"]], cwd=root)


def _read(cfg, cwd):
    """The generated files that exist under cwd: {repo-relative path: bytes}."""
    return {p: (Path(cwd) / p).read_bytes() for p in kb.generated(cfg) if (Path(cwd) / p).is_file()}


def _write(cwd, files):
    for p, data in files.items():
        f = Path(cwd) / p
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)


def ensure(cfg, root, lock=contextlib.nullcontext):
    """The index home, created on first need: a detached worktree at <remote>/<base>, seeded with the main
    checkout's generated files when <base> has none, then `kb update` without LLM (refresh fills summaries after a
    merge). Returns its path."""
    h = home(cfg)
    if kb.has_index(cfg, h):
        return h
    if not h.exists():
        h.parent.mkdir(parents=True, exist_ok=True)
        with lock():
            sh(["git", "worktree", "prune"], cwd=root, check=False)
            sh(["git", "worktree", "add", "-q", "--detach", str(h), _upstream(cfg)], cwd=root)
        log(f"kb: index home created at {h}")
    if not kb.has_index(cfg, h):
        _write(h, _read(cfg, root))
    kb.update(cfg, h, use_llm=False)
    return h


def refresh(cfg, root, use_llm=True, claude=None, cost_log=None, lock=contextlib.nullcontext):
    """Fetch, move the index home to <remote>/<base> keeping its local generated files, then an incremental
    `kb update`. Returns kb.update's stats plus `head` (short sha indexed)."""
    _fetch(cfg, root, lock)
    h = ensure(cfg, root, lock=lock)  # summaries come with the update below
    local = _read(cfg, h)
    sh(["git", "checkout", "-q", "-f", "--detach", _upstream(cfg)], cwd=h)
    _write(h, local)
    res = kb.update(cfg, h, use_llm=use_llm, cost_log=cost_log, claude=claude)
    return {**res, "head": out(["git", "rev-parse", "--short", "HEAD"], cwd=h)}


def build(cfg, root, lock=contextlib.nullcontext):
    """A commit on top of <remote>/<base> with the index home's generated files, through a temporary git index (the
    home's checkout is not touched). Returns (sha, changed paths), or (None, []) when <base> already has them."""
    _fetch(cfg, root, lock)
    h, up = home(cfg), _upstream(cfg)
    if not kb.has_index(cfg, h):
        raise RuntimeError("no knowledge base yet: run `agent-kit kb update` first")
    with tempfile.TemporaryDirectory() as t:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(t) / "index")}
        sh(["git", "read-tree", up], cwd=h, env=env)
        sh(["git", "add", "-f", "--", *(p for p in kb.generated(cfg) if (h / p).is_file())], cwd=h, env=env)
        changed = out(["git", "diff", "--cached", "--name-only", up], cwd=h, env=env).splitlines()
        if not changed:
            return None, []
        tree = out(["git", "write-tree"], cwd=h, env=env)
    return out(["git", "commit-tree", tree, "-p", up, "-m", TITLE], cwd=h), changed


def push(cfg, root, sha, branch, last=None, lock=contextlib.nullcontext):
    """Point <remote>/<branch> at sha, replacing what the last publish pushed (`last`, its full sha). A branch
    holding anything else (someone pushed to it) is never overwritten: RuntimeError. --force-with-lease on the sha
    read here closes the race in between."""
    remote = cfg["branch"]["remote"]
    with lock():
        now = out(["git", "ls-remote", remote, f"refs/heads/{branch}"], cwd=root).split("\t")[0]
        if now and not (last and now.startswith(last)):
            raise RuntimeError(f"{remote}/{branch} has commits kb publish did not push ({now[:7]}): merge or close "
                               f"its PR and delete the branch, or set kb.publish_branch")
        sh(["git", "push", "-q", f"--force-with-lease=refs/heads/{branch}:{now}", remote, f"{sha}:refs/heads/{branch}"],
           cwd=root)


def overview(cfg):
    """What report and doctor show (and reconcile's publish_every counts): {home: exists, last_refresh: row|None,
    last_publish: last good publish row|None, pr: its PR, unpublished: done runs merged after it}."""
    d = runs_dir(cfg)
    rows = read_jsonl(d / KB_LOG)
    refreshes = [r for r in rows if r.get("action") == "refresh"]
    good = [r for r in rows if r.get("action") == "publish" and not r.get("error")]
    last = good[-1] if good else None
    since = last["ts"] if last else 0
    merged = [read_json(p / "state.json", {}).get("merged") for p in d.iterdir() if p.is_dir() and p.name.isdigit()] \
        if d.is_dir() else []
    return {"home": kb.has_index(cfg, home(cfg)),
            "last_refresh": refreshes[-1] if refreshes else None, "last_publish": last,
            "pr": next((r["pr"] for r in reversed(good) if r.get("pr")), None),
            "unpublished": sum(1 for t in merged if t and t > since)}


def publish_due(cfg, o):
    """kb.publish_every reached by overview o's unpublished merges (never when 0 = off)."""
    every = cfg["kb"]["publish_every"]
    return bool(every) and every > 0 and o["unpublished"] >= every


def last_commit(cfg):
    """Full sha the last successful publish pushed (None before the first)."""
    o = overview(cfg)["last_publish"]
    return (o or {}).get("commit")
