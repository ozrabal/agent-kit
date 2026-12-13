"""What implement and fix sessions must not change: the run's own inputs (git hooks, CI, kit state, session
settings) and the files the gates run. Pure except tracked_files(): callers pass tracked files and ticket text."""
import posixpath
import re
import shlex

from . import kb
from .util import sh


def pattern_hit(rel, patterns):
    """The first guard.protected glob that matches the repo-relative path, or None (kb.matches: `**` crosses
    folders and also matches none)."""
    return next((p for p in patterns if kb.matches(rel, [p])), None)


def _words(cmd):
    try:
        return shlex.split(cmd)
    except ValueError:  # unbalanced quotes: the gate fails anyway, but its paths still count
        return cmd.split()


def gate_files(cfg, tracked):
    """Tracked files named by a gate, autofix or file-gate command (e.g. `bash scripts/check.sh`), as a word or a
    `--flag=value`, from the repo root or the command's `cwd`; sorted. A session that edits one could make a
    failing gate pass."""
    tracked, found = set(tracked), set()
    for g in [*cfg["gates"], *cfg["autofix"], *cfg["file_gates"]]:
        cmd, cwd = (g["cmd"], g.get("cwd") or ".") if isinstance(g, dict) else (g, ".")
        for w in _words(cmd):
            for p in (w, w.split("=", 1)[1] if w.startswith("-") and "=" in w else None):
                if p:
                    found |= {q for q in {posixpath.normpath(p), posixpath.normpath(f"{cwd}/{p}")} if q in tracked}
    return sorted(found)


# never unlocked by a ticket naming them: the kit's state, git internals and the session's own settings
LOCKED = (".git/**", ".agent/**", ".claude/**")
# a path-like word of ticket text: has a `/` or a `.` inside, quotes and trailing punctuation trimmed
_PATH_WORD = re.compile(r"[\w.@+-]*[\w@+-][/.][\w./@+-]*[\w@+-]")


def reason(rel, patterns, files, allowed):
    """Why a session may not change the repo-relative path, or None. patterns: guard.protected; files: gate
    files of the run; allowed: protected paths the ticket names (LOCKED ones stay protected)."""
    hit = pattern_hit(rel, patterns)
    why = f"is protected ({hit})" if hit else "is run by a gate" if rel in files else None
    if why and rel in allowed and not pattern_hit(rel, LOCKED):
        return None
    return why


def path_words(text):
    """The path-like words of a text (a `/` or `.` inside), normalized."""
    return {posixpath.normpath(w) for w in _PATH_WORD.findall(text or "")}


def named(text, patterns, files):
    """The protected paths (guard.protected or gate files) that the ticket text names exactly, sorted."""
    words = path_words(text)
    words |= {f for f in files if re.search(rf"(?<![\w./-]){re.escape(f)}(?![\w/-]|\.\w)", text or "")}
    return sorted(w for w in words if reason(w, patterns, files, []))


def tracked_files(cfg, cwd, run=sh):
    """Files tracked on <remote>/<base> (what a run starts from), else in cwd's checkout; [] outside git."""
    upstream = f"{cfg['branch']['remote']}/{cfg['branch']['base']}"
    for cmd in (["git", "ls-tree", "-r", "--name-only", upstream], ["git", "ls-files"]):
        r = run(cmd, cwd=cwd, check=False)
        if r.returncode == 0:
            return r.stdout.splitlines()
    return []


def state(cfg, tracked, ticket_text):
    """What a run records in state.json `protected` at its start, for the guard and the review check."""
    files = gate_files(cfg, tracked)
    return {"files": files, "allowed": named(ticket_text, cfg["guard"]["protected"], files)}


ISSUE = "changes its own gates or CI"


def findings(changed, patterns, files, allowed):
    """A blocking review finding for each changed path a session may not change (in `changed` order). `by: script`:
    not the review model's (doctor review evidence leaves it out)."""
    return [{"severity": "major", "file": p, "line": 0, "issue": f"{ISSUE}: {p} {why}",
             "fix": "revert it; if the change is wanted, name the file in the ticket and run it again", "by": "script"}
            for p in changed if (why := reason(p, patterns, files, allowed))]


def line(cfg, tracked):
    """`run --dry-run` and `doctor`: the protected paths in effect."""
    files = gate_files(cfg, tracked)
    return (f"{', '.join(cfg['guard']['protected']) or 'no patterns'}; gate files: {', '.join(files) or 'none'}; "
            f"a ticket that names a file unlocks it (not {', '.join(LOCKED)})")


def problem(cfg):
    """Why the protected list is unsafe, or "": guard.protected leaves out a kit internal."""
    left = [p for p in LOCKED if not pattern_hit(p.replace("**", "x"), cfg["guard"]["protected"])]
    return f"guard.protected leaves out {', '.join(left)}: a session can change them" if left else ""
