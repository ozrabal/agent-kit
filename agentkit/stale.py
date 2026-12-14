"""Stale-ticket triage before implement (loop.triage), script only: the paths a ticket names still exist, no other
open PR touches its files, and its optional `Check:` command does not already pass. Pure except deleted()."""
import posixpath
import re

from . import followup
from .protect import path_words
from .util import sh

PATHS, OVERLAP, CHECK = "paths", "overlap", "check"  # the triage points, as named in the stale comment
_TICKED = re.compile(r"`([^`\s]+)`")
# `Check: `<command>`` at the start of a line (a list marker or bold around Check: allowed); prose is no command
_CHECK = re.compile(r"^[\s>*-]*(?:\*\*|__)?check:(?:\*\*|__)?[ \t]*`([^`\n]+)`[ \t]*$", re.I | re.M)
BROKEN = (126, 127)  # cannot run, not found: the check itself is broken


def ticket_text(issue):
    """What the triage reads: the title and the body."""
    return f"{issue['title']}\n{issue.get('body') or ''}"


def named(text):
    """Path-like words of the ticket text (with a `/` or `.` inside; backticked ones may end in `/`), sorted."""
    words = path_words(text) | {posixpath.normpath(w.rstrip("/")) for w in _TICKED.findall(text or "")
                                if re.search(r"[/.]", w)}
    return sorted({w.lstrip("/") for w in words} - {"", ".", ".."})


def _under(path, word):
    return path == word or path.startswith(word + "/")


def gone(words, tracked, deleted):
    """The named words that are no file or folder of the base now but were deleted from it (git history): a
    ticket may name files it wants created, so only a path that existed counts as gone."""
    return [w for w in words if not any(_under(t, w) for t in tracked) and any(_under(d, w) for d in deleted)]


def deleted(cfg, cwd, words, run=sh):
    """Files deleted (or renamed away) in the history of <remote>/<base> (else HEAD) that are a named word or lie
    in a named folder, sorted; [] outside git. One git call."""
    if not words:
        return []
    upstream = f"{cfg['branch']['remote']}/{cfg['branch']['base']}"
    for ref in (upstream, "HEAD"):
        r = run(["git", "--literal-pathspecs", "log", "--no-renames", "--diff-filter=D", "--name-only", "--format=",
                 ref, "--", *words], cwd=cwd, check=False)
        if r.returncode == 0:
            return sorted(set(r.stdout.split("\n")) - {""})
    return []


def ticket_files(words, tracked):
    """Tracked files the ticket names, or that lie in a folder it names, sorted."""
    return sorted({t for t in tracked for w in words if _under(t, w)})


def overlap(files, prs, own_pr=None, own_branch=None, number=None):
    """Open PRs ({number, branch, files, closes}) that touch any of the files, the ticket's own PR left out (its
    run's PR or branch, or a PR that closes ticket `number`): [{number, files}] in PR order."""
    mine, found = set(files), []
    for p in prs:
        if p["number"] == own_pr or (own_branch and p.get("branch") == own_branch) or number in (p.get("closes") or []):
            continue
        hit = sorted(mine & set(p.get("files") or []))
        if hit:
            found.append({"number": p["number"], "files": hit})
    return found


def overlap_text(hits):
    """overlap() as evidence: `PR #9 touches a.py, b.py; PR #12 touches c.py`."""
    return "; ".join(f"PR #{h['number']} touches {', '.join(h['files'])}" for h in hits)


def unfenced(body):
    """body without its code fences (``` or ~~~ blocks, the fence lines included): examples are no checks."""
    keep, fence = [], False
    for line in (body or "").splitlines(keepends=True):
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
        elif not fence:
            keep.append(line)
    return "".join(keep)


def check_commands(body):
    """The commands of the ticket's `Check: `<command>`` lines outside code fences, in body order, each once."""
    cmds = (m.strip() for m in _CHECK.findall(unfenced(body)))
    return list(dict.fromkeys(c for c in cmds if c))


def checks_verdict(codes):
    """Why the exit codes of a ticket's checks ({cmd: code}) make it stale, or None: any check broken, or every
    check already passing (one still failing: the work is still to do)."""
    for cmd, code in codes.items():
        if code in BROKEN:
            return f"`{cmd}`: {check_verdict(code)}"
    if codes and all(c == 0 for c in codes.values()):
        cmd = next(iter(codes))
        return f"`{cmd}`: {check_verdict(0)}" if len(codes) == 1 else \
            f"all {len(codes)} checks already pass: the work is done or the ticket is stale"
    return None


def broken_text(code):
    """`broken (exit 127: command not found)` for a BROKEN exit code."""
    return f"broken (exit {code}: {'not executable' if code == 126 else 'command not found'})"


def check_verdict(code):
    """Why the check's exit code makes the ticket stale, or None (any other failure: the work is still to do)."""
    if code == 0:
        return "the check already passes: the work is done or the ticket is stale"
    if code in BROKEN:
        return f"the check is {broken_text(code)}"
    return None


def comment(point, evidence, labels):
    """The issue comment of a stale ticket (moved to the refine label)."""
    return (f"stale: {point} · {evidence}\n\nThe loop did not start this ticket (script triage before implement, "
            f"`loop.triage`). Update the ticket, then set `{labels['ready']}` again.\n\n{followup.MARKER}")
